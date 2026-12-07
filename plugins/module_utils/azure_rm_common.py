# Copyright (c) 2016 Matt Davis, <mdavis@ansible.com>
#                    Chris Houseknecht, <house@redhat.com>
#
# GNU General Public License v3.0+ (see COPYING or https://www.gnu.org/licenses/gpl-3.0.txt)

from __future__ import absolute_import, division, print_function
__metaclass__ = type


import os
import re
import types
import copy
import inspect
import traceback
import json
import logging
import sys
import uuid

from os.path import expanduser
import configparser
import urllib.parse as urlparse

from ansible.module_utils.basic import \
    AnsibleModule, missing_required_lib, env_fallback, remove_values

try:
    from ansible.module_utils.ansible_release import __version__ as ANSIBLE_VERSION
except Exception:
    ANSIBLE_VERSION = 'unknown'

AZURE_COMMON_ARGS = dict(
    auth_source=dict(
        type='str',
        choices=['auto', 'cli', 'env', 'credential_file', 'msi'],
        fallback=(env_fallback, ['ANSIBLE_AZURE_AUTH_SOURCE']),
        default="auto"
    ),
    profile=dict(type='str'),
    subscription_id=dict(type='str'),
    client_id=dict(type='str', no_log=True),
    secret=dict(type='str', no_log=True),
    tenant=dict(type='str', no_log=True),
    ad_user=dict(type='str', no_log=True),
    password=dict(type='str', no_log=True),
    cloud_environment=dict(type='str', default='AzureCloud'),
    cert_validation_mode=dict(type='str', choices=['validate', 'ignore']),
    api_profile=dict(type='str', default='latest'),
    adfs_authority_url=dict(type='str', default=None),
    log_mode=dict(type='str'),
    log_path=dict(type='str'),
    x509_certificate_path=dict(type='path', no_log=True),
    thumbprint=dict(type='str', no_log=True),
    disable_instance_discovery=dict(type='bool', default=False),
    oidc_token=dict(type='str', no_log=True),  # direct JWT assertion
    oidc_token_file_path=dict(type='path', no_log=True)  # path to JWT assertion file
)

AZURE_CREDENTIAL_ENV_MAPPING = dict(
    profile='AZURE_PROFILE',
    subscription_id='AZURE_SUBSCRIPTION_ID',
    client_id='AZURE_CLIENT_ID',
    secret='AZURE_SECRET',
    tenant='AZURE_TENANT',
    ad_user='AZURE_AD_USER',
    password='AZURE_PASSWORD',
    cloud_environment='AZURE_CLOUD_ENVIRONMENT',
    cert_validation_mode='AZURE_CERT_VALIDATION_MODE',
    adfs_authority_url='AZURE_ADFS_AUTHORITY_URL',
    x509_certificate_path='AZURE_X509_CERTIFICATE_PATH',
    thumbprint='AZURE_THUMBPRINT',
    disable_instance_discovery='AZURE_DISABLE_INSTANCE_DISCOVERY',
    oidc_token='AZURE_FEDERATED_TOKEN',
    oidc_token_file_path='AZURE_FEDERATED_TOKEN_FILE'
)

# Fallback env-var names honoured when the primary is unset (e.g. AKS workload-identity webhook uses AZURE_TENANT_ID).
AZURE_CREDENTIAL_ENV_MAPPING_FALLBACK = dict(
    tenant='AZURE_TENANT_ID',
)

# Named logger per azure-sdk-for-python design guidelines.
AZCOLLECTION_LOGGER_NAME = 'azure.azcollection'

# Response headers kept in failure payloads: x-ms-* plus what Microsoft support asks for.
SUPPORT_RESPONSE_HEADERS = frozenset({'date', 'x-msedge-ref', 'request-id', 'client-request-id'})

# x-ms-* response headers that carry secrets and are redacted.
SENSITIVE_RESPONSE_HEADERS = frozenset({
    'x-ms-encryption-key', 'x-ms-encryption-key-sha256',
    'x-ms-copy-source-authorization',
    'x-ms-authorization-auxiliary',
})


class _AzcollectionCorrelationFilter(logging.Filter):
    def __init__(self, correlation_id):
        super().__init__()
        self.correlation_id = correlation_id

    def filter(self, record):
        record.correlation_id = self.correlation_id
        return True


class _AzcollectionIdsOnlyFilter(logging.Filter):
    # Task no_log: true -> only id records reach the file (AnsibleModule.log() writes nothing in that case).
    def filter(self, record):
        return getattr(record, 'azcollection_ids_only', False)


class SecureFileHandler(logging.FileHandler):
    # Append-only (no rotation: parallel module processes share log_path and rollover races drop lines).
    # Creates the log file with 0o600 permissions (owner read/write only).
    def _open(self):
        fd = os.open(self.baseFilename, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        return os.fdopen(fd, self.mode, encoding=self.encoding)


class SDKProfile(object):  # pylint: disable=too-few-public-methods

    def __init__(self, default_api_version, profile=None):
        """Constructor.

        :param str default_api_version: Default API version if not overridden by a profile. Nullable.
        :param profile: A dict operation group name to API version.
        :type profile: dict[str, str]
        """
        self.profile = profile if profile is not None else {}
        self.profile[None] = default_api_version

    @property
    def default_api_version(self):
        return self.profile[None]


# FUTURE: this should come from the SDK or an external location.
# For now, we have to copy from azure-cli
AZURE_API_PROFILES = {
    'latest': {
        'AuthorizationManagementClient': '2020-04-01-preview',
        'ContainerInstanceManagementClient': '2018-02-01-preview',
        'ComputeManagementClient': dict(
            default_api_version='2018-10-01',
            resource_skus='2018-10-01',
            disks='2018-06-01',
            snapshots='2018-10-01',
            virtual_machine_run_commands='2018-10-01'
        ),
        'ManagementGroupsClient': '2020-05-01',
        'NetworkManagementClient': '2019-11-01',
        'ResourceManagementClient': '2019-10-01',
        'SearchManagementClient': '2020-08-01',
        'StorageManagementClient': '2021-06-01',
        'SubscriptionClient': '2019-11-01',
        'WebSiteManagementClient': '2021-03-01',
        'ManagementLockClient': '2016-09-01',
        'DataLakeStoreAccountManagementClient': '2016-11-01',
        'NotificationHubsManagementClient': '2016-03-01',
        'EventHubManagementClient': '2021-11-01',
        'GenericRestClient': 'latest',
        'DnsManagementClient': '2018-05-01',
        'PrivateDnsManagementClient': 'latest',
        'ContainerServiceClient': '2022-02-01',
        'SqlManagementClient': 'latest',
        'ContainerRegistryManagementClient': '2021-09-01',
        'MarketplaceOrderingAgreements': 'latest',
        'TrafficManagerManagementClient': 'latest',
        'MonitorManagementClient': '2016-03-01',
        'LogAnalyticsManagementClient': 'latest',
        'ServiceBusManagementClient': 'latest',
        'AutomationClient': 'latest',
        'IotHubClient': 'latest',
        'RecoveryServicesClient': 'latest',
        'RecoveryServicesBackupClient': 'latest',
        'DataProtectionMgmtClient': 'latest',
        'DataFactoryManagementClient': 'latest',
        'KeyVaultManagementClient': '2026-02-01',
        'HDInsightManagementClient': 'latest',
        'DevTestLabsClient': 'latest',
        'CosmosDBManagementClient': 'latest',
        'CdnManagementClient': '2017-04-02',
        'BatchManagementClient': 'latest',
        'EventGridManagementClient': '2025-02-15',
        'AppConfigurationManagementClient': '2024-05-01',
        'HybridComputeManagementClient': 'latest',
        'CognitiveServicesManagementClient': 'latest',
        'AzureDatabricksManagementClient': 'latest',
        'ApplicationClient': '2019-07-01',
        'RedisEnterpriseManagementClient': 'latest',
    },
    '2019-03-01-hybrid': {
        'StorageManagementClient': '2017-10-01',
        'NetworkManagementClient': '2017-10-01',
        'ComputeManagementClient': SDKProfile('2017-12-01', {
            'resource_skus': '2017-09-01',
            'disks': '2017-03-30',
            'snapshots': '2017-03-30'
        }),
        'ManagementLinkClient': '2016-09-01',
        'ManagementLockClient': '2016-09-01',
        'PolicyClient': '2016-12-01',
        'ResourceManagementClient': '2018-05-01',
        'EventHubManagementClient': '2018-05-04',
        'SubscriptionClient': '2016-06-01',
        'DnsManagementClient': '2016-04-01',
        'KeyVaultManagementClient': '2016-10-01',
        'AuthorizationManagementClient': SDKProfile('2015-07-01', {
            'classic_administrators': '2015-06-01',
            'policy_assignments': '2016-12-01',
            'policy_definitions': '2016-12-01'
        }),
        'KeyVaultClient': '2016-10-01',
        'azure.multiapi.storage': '2017-11-09',
        'azure.multiapi.cosmosdb': '2017-04-17'
    },
    '2018-03-01-hybrid': {
        'StorageManagementClient': '2016-01-01',
        'NetworkManagementClient': '2017-10-01',
        'ComputeManagementClient': SDKProfile('2017-03-30'),
        'ManagementLinkClient': '2016-09-01',
        'ManagementLockClient': '2016-09-01',
        'PolicyClient': '2016-12-01',
        'ResourceManagementClient': '2018-02-01',
        'SubscriptionClient': '2016-06-01',
        'DnsManagementClient': '2016-04-01',
        'KeyVaultManagementClient': '2016-10-01',
        'AuthorizationManagementClient': SDKProfile('2015-07-01', {
            'classic_administrators': '2015-06-01'
        }),
        'KeyVaultClient': '2016-10-01',
        'azure.multiapi.storage': '2017-04-17',
        'azure.multiapi.cosmosdb': '2017-04-17'
    },
    '2017-03-09-profile': {
        'StorageManagementClient': '2016-01-01',
        'NetworkManagementClient': '2015-06-15',
        'ComputeManagementClient': SDKProfile('2016-03-30'),
        'ManagementLinkClient': '2016-09-01',
        'ManagementLockClient': '2015-01-01',
        'PolicyClient': '2015-10-01-preview',
        'ResourceManagementClient': '2016-02-01',
        'SubscriptionClient': '2016-06-01',
        'DnsManagementClient': '2016-04-01',
        'KeyVaultManagementClient': '2016-10-01',
        'AuthorizationManagementClient': SDKProfile('2015-07-01', {
            'classic_administrators': '2015-06-01'
        }),
        'KeyVaultClient': '2016-10-01',
        'azure.multiapi.storage': '2015-04-05'
    }
}

AZURE_TAG_ARGS = dict(
    tags=dict(type='dict'),
    append_tags=dict(type='bool', default=True),
)

AZURE_COMMON_REQUIRED_IF = [
    ('log_mode', 'file', ['log_path'])
]

ANSIBLE_USER_AGENT = 'Ansible/{0}'.format(ANSIBLE_VERSION)
CLOUDSHELL_USER_AGENT_KEY = 'AZURE_HTTP_USER_AGENT'
VSCODEEXT_USER_AGENT_KEY = 'VSCODEEXT_USER_AGENT'

CIDR_PATTERN = re.compile(r"(([0-9]|[1-9][0-9]|1[0-9]{2}|2[0-4][0-9]|25[0-5])\.){3}([0-9]|[1-9][0-9]|1"
                          r"[0-9]{2}|2[0-4][0-9]|25[0-5])(/([0-9]|[1-2][0-9]|3[0-2]))")

AZURE_SUCCESS_STATE = "Succeeded"

AZURE_IMPORT_ERROR = None


try:
    import importlib
except ImportError:
    # This passes the sanity import test, but does not provide a user friendly error message.
    # Doing so would require catching Exception for all imports of Azure dependencies in modules and module_utils.
    importlib = None

# Imports
try:
    from enum import Enum
    from azure.mgmt.core.tools import parse_resource_id, resource_id, is_valid_resource_id
    from azure.mgmt.network import NetworkManagementClient
    from azure.mgmt.network import models as NetworkModels
    from azure.mgmt.resource.resources import ResourceManagementClient
    from azure.mgmt.managementgroups import ManagementGroupsAPI as ManagementGroupsClient
    from azure.mgmt.resource.subscriptions import SubscriptionClient
    from azure.mgmt.storage import StorageManagementClient
    import azure.mgmt.storage.models as StorageModels
    from azure.mgmt.compute import ComputeManagementClient
    from azure.mgmt.dns import DnsManagementClient
    from azure.mgmt.privatedns import PrivateDnsManagementClient
    import azure.mgmt.privatedns.models as PrivateDnsModels
    from azure.mgmt.monitor import MonitorManagementClient
    from azure.mgmt.web import WebSiteManagementClient
    from azure.mgmt.containerservice import ContainerServiceClient
    import azure.mgmt.containerservice.models as ContainerServiceModels
    from azure.mgmt.containerservicefleet import ContainerServiceFleetMgmtClient
    from azure.mgmt.marketplaceordering import MarketplaceOrderingAgreements
    from azure.mgmt.trafficmanager import TrafficManagerManagementClient
    from azure.storage.blob import BlobServiceClient
    from azure.storage.fileshare import ShareDirectoryClient, ShareClient, ShareFileClient
    from azure.mgmt.authorization import AuthorizationManagementClient
    from azure.mgmt.msi import ManagedServiceIdentityClient
    from azure.mgmt.sql import SqlManagementClient
    from azure.mgmt.servicebus import ServiceBusManagementClient
    from azure.mgmt.postgresqlflexibleservers import PostgreSQLManagementClient as PostgreSQLFlexibleManagementClient
    from azure.mgmt.mysqlflexibleservers import MySQLManagementClient as MySQLFlexibleManagementClient
    from azure.mgmt.containerregistry import ContainerRegistryManagementClient
    from azure.mgmt.containerinstance import ContainerInstanceManagementClient
    from azure.mgmt.appcontainers import ContainerAppsAPIClient
    from azure.mgmt.loganalytics import LogAnalyticsManagementClient
    import azure.mgmt.loganalytics.models as LogAnalyticsModels
    from azure.mgmt.automation import AutomationClient
    import azure.mgmt.automation.models as AutomationModel
    from azure.mgmt.iothub import IotHubClient
    from azure.mgmt.iothub import models as IoTHubModels
    from azure.mgmt.resource.locks import ManagementLockClient
    from azure.mgmt.resource.policy import PolicyClient
    from azure.mgmt.recoveryservices import RecoveryServicesClient
    from azure.mgmt.recoveryservicesbackup import RecoveryServicesBackupClient
    import azure.mgmt.recoveryservicesbackup.activestamp.models as RecoveryServicesBackupModels
    from azure.mgmt.search import SearchManagementClient
    from azure.mgmt.notificationhubs import NotificationHubsManagementClient
    from azure.mgmt.eventhub import EventHubManagementClient
    from azure.mgmt.datafactory import DataFactoryManagementClient
    import azure.mgmt.datafactory.models as DataFactoryModel
    from azure.identity._credentials import client_secret, user_password, certificate, managed_identity
    from azure.identity import AzureCliCredential, ClientAssertionCredential
    from kiota_authentication_azure.azure_identity_authentication_provider import AzureIdentityAuthenticationProvider
    from msgraph_core import GraphClientFactory, NationalClouds
    from msgraph import GraphRequestAdapter, GraphServiceClient
    from azure.mgmt.batch import BatchManagementClient
    from azure.mgmt.batch import models as BatchManagementModel
    from azure.mgmt.resourcehealth import ResourceHealthMgmtClient
    from azure.mgmt.cdn import CdnManagementClient
    from azure.mgmt.hybridcompute import HybridComputeManagementClient
    from azure.mgmt.cognitiveservices import CognitiveServicesManagementClient
    from azure.mgmt.cosmosdb import CosmosDBManagementClient
    from azure.mgmt.synapse import SynapseManagementClient
    from azure.mgmt.databricks import AzureDatabricksManagementClient
    import azure.mgmt.databricks.models as DatabricksModels
    from azure.mgmt.dataprotection import DataProtectionMgmtClient
    from azure.mgmt.resource.managedapplications import ApplicationClient
    import azure.mgmt.resource.managedapplications.models as ManagedApplicationModels
    from azure.mgmt.redisenterprise import RedisEnterpriseManagementClient

except ImportError as exc:
    AZURE_IMPORT_ERROR = traceback.format_exc()

from base64 import b64encode, b64decode
from hashlib import sha256
from hmac import HMAC
from time import time
import subprocess

try:
    from urllib import (urlencode, quote_plus)
except ImportError:
    from urllib.parse import (urlencode, quote_plus)

try:
    from azure.cli.core.util import CLIError
    from azure.cli.core import cloud as azure_cloud
except ImportError:
    CLIError = Exception

try:
    from azure.core.exceptions import HttpResponseError
except ImportError:
    HttpResponseError = None

try:
    from kiota_abstractions.api_error import APIError
except ImportError:
    APIError = None


def _is_service_error(exception):
    return ((HttpResponseError is not None and isinstance(exception, HttpResponseError))
            or (APIError is not None and isinstance(exception, APIError)))


def azure_error_details(exception=None):
    '''
    Extract Microsoft-support diagnostics from an azure-core HttpResponseError
    or a Microsoft Graph (kiota) APIError.

    Defaults to the exception currently being handled and follows the
    __cause__/__context__ chain, so wrapped SDK errors are found too.
    Returns an empty dict when no such error is involved.
    '''
    # Default to the exception being handled, then walk the wrap chain to the service error.
    if exception is None:
        exception = sys.exc_info()[1]
    seen = set()
    while exception is not None and not _is_service_error(exception):
        if id(exception) in seen:
            return {}
        seen.add(id(exception))
        exception = exception.__cause__ or exception.__context__
    if exception is None:
        return {}

    # Where each SDK keeps the response: azure-core on .response, Graph on .response_headers/.error.
    if HttpResponseError is not None and isinstance(exception, HttpResponseError):
        response = getattr(exception, 'response', None)
        headers = getattr(response, 'headers', None) or {}
        status_code, reason = getattr(exception, 'status_code', None), getattr(exception, 'reason', None)
        odata = getattr(exception, 'error', None)
        innererror = getattr(odata, 'innererror', None) or {}
    else:
        headers = getattr(exception, 'response_headers', None) or {}
        status_code, reason = getattr(exception, 'response_status_code', None), None
        odata = getattr(exception, 'error', None)
        inner = getattr(odata, 'inner_error', None)
        innererror = dict((k, str(getattr(inner, k))) for k in ('request_id', 'client_request_id', 'date')
                          if getattr(inner, k, None) is not None)

    # HTTP status, request ids and the support-relevant headers only (x-ms-*, Date, X-MSEdge-Ref, Graph ids).
    headers = dict((k, '[REDACTED]' if k.lower() in SENSITIVE_RESPONSE_HEADERS else v)
                   for k, v in headers.items()
                   if k.lower().startswith('x-ms-') or k.lower() in SUPPORT_RESPONSE_HEADERS)
    lower_headers = dict((k.lower(), v) for k, v in headers.items())
    details = dict(response_metadata=dict(
        status_code=status_code,
        reason=reason,
        request_id=lower_headers.get('x-ms-request-id') or lower_headers.get('request-id') or innererror.get('request_id'),
        correlation_request_id=lower_headers.get('x-ms-correlation-request-id'),
        http_headers=headers,
    ))

    # ODataV4 error body (code, message, target, details).
    if odata is not None:
        details['error'] = dict(
            code=getattr(odata, 'code', None),
            message=getattr(odata, 'message', None),
            target=getattr(odata, 'target', None),
            details=[dict(code=getattr(d, 'code', None), message=getattr(d, 'message', None), target=getattr(d, 'target', None))
                     for d in (getattr(odata, 'details', None) or [])],
            innererror=innererror,
        )

    # Paging token, present when a list call fails mid-way.
    continuation_token = getattr(exception, 'continuation_token', None)
    if continuation_token:
        details['continuation_token'] = continuation_token
    return details


def azure_id_to_dict(id):
    pieces = re.sub(r'^\/', '', id).split('/')
    result = {}
    index = 0
    while index < len(pieces) - 1:
        result[pieces[index]] = pieces[index + 1]
        index += 1
    return result


def format_resource_id(val, subscription_id, namespace, types, resource_group):
    return resource_id(name=val,
                       resource_group=resource_group,
                       namespace=namespace,
                       type=types,
                       subscription=subscription_id) if not is_valid_resource_id(val) else val


def normalize_location_name(name):
    return name.replace(' ', '').lower()


def _extract_missing_module(import_error):
    """
    Extract missing module name from ImportError traceback.
    Returns None if not detectable.
    """
    if not import_error:
        return None

    match = re.search(r"No module named '([^']+)'", import_error)
    if match:
        return match.group(1)

    return None


class AzureRMModuleBase(object):
    def __init__(self, derived_arg_spec, bypass_checks=False, no_log=False,
                 check_invalid_arguments=None, mutually_exclusive=None, required_together=None,
                 required_one_of=None, add_file_common_args=False, supports_check_mode=False,
                 required_if=None, supports_tags=True, facts_module=False, skip_exec=False,
                 is_ad_resource=False, required_by=None):

        merged_arg_spec = dict()
        merged_arg_spec.update(AZURE_COMMON_ARGS)
        if supports_tags:
            merged_arg_spec.update(AZURE_TAG_ARGS)

        if derived_arg_spec:
            merged_arg_spec.update(derived_arg_spec)

        merged_required_if = list(AZURE_COMMON_REQUIRED_IF)
        if required_if:
            merged_required_if += required_if

        if not required_by:
            required_by = dict()

        self.module = AnsibleModule(argument_spec=merged_arg_spec,
                                    bypass_checks=bypass_checks,
                                    no_log=no_log,
                                    mutually_exclusive=mutually_exclusive,
                                    required_together=required_together,
                                    required_one_of=required_one_of,
                                    add_file_common_args=add_file_common_args,
                                    supports_check_mode=supports_check_mode,
                                    required_if=merged_required_if,
                                    required_by=required_by)

        # Kept across repeated __init__ calls (e.g. azure_rm_dnsrecordset's skip_exec first pass).
        self.correlation_id = getattr(self, 'correlation_id', None) or str(uuid.uuid4())
        self._configure_azure_logging()

        if AZURE_IMPORT_ERROR:
            missing_mod = _extract_missing_module(AZURE_IMPORT_ERROR)

            if missing_mod:
                msg = (
                    "Failed to import the required Python library ({0}). "
                    "Please install them by running: "
                    "pip install -r requirements.txt. "
                    "If the required library is installed, but Ansible is using the wrong "
                    "Python interpreter, please consult the documentation on "
                    "ansible_python_interpreter."
                ).format(missing_mod)
            else:
                msg = missing_required_lib("Azure SDK dependencies")

            self.fail(msg=msg, exception=AZURE_IMPORT_ERROR)

        self._authorization_client = None
        self._msi_client = None
        self._network_client = None
        self._storage_client = None
        self._subscription_client = None
        self._management_group_client = None
        self._resource_client = None
        self._compute_client = None
        self._disk_client = None
        self._image_version_client = None
        self._multi_disk_client = None
        self._diskencryptionset_client = None
        self._image_client = None
        self._dns_client = None
        self._private_dns_client = None
        self._web_client = None
        self._marketplace_client = None
        self._sql_client = None
        self._mysql_flexible_client = None
        self._postgresql_flexible_client = None
        self._containerregistry_client = None
        self._containerregistrytoken_client = None
        self._containerinstance_client = None
        self._containerservicefleet_client = None
        self._managedcluster_client = None
        self._containerapps_client = None
        self._traffic_manager_management_client = None
        self._monitor_autoscale_settings_client = None
        self._monitor_log_profiles_client = None
        self._monitor_diagnostic_settings_client = None
        self._monitor_data_collection_rules_client = None
        self._monitor_management_client_action_groups = None
        self._monitor_management_client_activity_log_alerts = None
        self._monitor_management_client_metric_alerts = None
        self._monitor_management_client_scheduled_query_rules = None
        self._resource = None
        self._log_analytics_client = None
        self._servicebus_client = None
        self._automation_client = None
        self._IoThub_client = None
        self._lock_client = None
        self._policy_client = None
        self._recovery_services_client = None
        self._recovery_services_legacy_client = None
        self._recovery_services_backup_client = None
        self._search_client = None
        self._datalake_store_client = None
        self._datafactory_client = None
        self._notification_hub_client = None
        self._event_hub_client = None
        self._batch_account_client = None
        self._resourcehealth_client = None
        self._cdn_client = None
        self._hybrid_compute_management_client = None
        self._cognitive_services_management_client = None
        self._databricks_client = None
        self._dataprotection_client = None
        self._cosmosdb_client = None
        self._managedapplication_client = None
        self._synapse_client = None
        self._redisenterprise_client = None

        self.check_mode = self.module.check_mode
        self.api_profile = self.module.params.get('api_profile')
        self.facts_module = facts_module
        # self.debug = self.module.params.get('debug')

        # delegate auth to AzureRMAuth class (shared with all plugin types)
        self.azure_auth = AzureRMAuth(fail_impl=self.fail, is_ad_resource=is_ad_resource, **self.module.params)

        # common parameter validation
        if self.module.params.get('tags'):
            self.validate_tags(self.module.params['tags'])

        if not skip_exec:
            try:
                res = self.exec_module(**self.module.params)
            except Exception as exc:
                # Azure/Graph errors a module did not catch (even wrapped) still fail with diagnostics; others keep the traceback.
                if azure_error_details(exc):
                    self.fail(str(exc), exception=traceback.format_exc())
                raise
            self.module.exit_json(**res)

    def exec_module(self, **kwargs):
        self.fail("Error: {0} failed to implement exec_module method.".format(self.__class__.__name__))

    def fail(self, msg, **kwargs):
        '''
        Shortcut for calling module.fail()

        Used by every module. Takes only a message; if called inside an except
        block handling an azure-core HttpResponseError or a Microsoft Graph
        APIError, the azure_error_details() fields are added automatically.
        Explicit kwargs take precedence.

        :param msg: Error message text.
        :param kwargs: Any key=value pairs
        :return: None
        '''
        # Azure diagnostics from the exception being handled, if any.
        for key, value in azure_error_details().items():
            kwargs.setdefault(key, value)
        if getattr(self, 'correlation_id', None):
            kwargs.setdefault('correlation_id', self.correlation_id)
        # Record the failure and its request ids in the log_mode=file log.
        metadata = kwargs.get('response_metadata') or {}
        ids = '[status_code={0} request_id={1} correlation_request_id={2}]'.format(
            metadata.get('status_code'), metadata.get('request_id'), metadata.get('correlation_request_id'))
        if getattr(self.module, 'no_log', False):
            logging.getLogger(AZCOLLECTION_LOGGER_NAME).warning('azcollection failure (message hidden by no_log) %s', ids,
                                                                extra=dict(azcollection_ids_only=True))
        else:
            self._log_masked(logging.WARNING, 'azcollection failure: {0} {1}'.format(msg, ids))
        self.module.fail_json(msg=msg, **kwargs)

    def _log_masked(self, level, msg):
        # The log file is written before fail_json/exit_json mask no_log values, so mask here.
        logger = logging.getLogger(AZCOLLECTION_LOGGER_NAME)
        if logger.isEnabledFor(level) and any(not isinstance(h, logging.NullHandler) for h in logger.handlers):
            logger.log(level, remove_values(str(msg), getattr(self.module, 'no_log_values', set())))

    def _configure_azure_logging(self):
        '''
        Configure the ``azure.azcollection`` named logger for this module invocation.

        Only ``log_mode: file`` with ``log_path`` writes anything: an append-only
        DEBUG-level file (mode 0o600). Any other log_mode value keeps the
        historical behavior of writing no log.
        '''
        logger = logging.getLogger(AZCOLLECTION_LOGGER_NAME)
        for h in list(logger.handlers):
            if getattr(h, '_azcollection_managed', False):
                logger.removeHandler(h)
                try:
                    h.close()
                except Exception:
                    pass

        log_to_file = self.module.params.get('log_mode') == 'file' and self.module.params.get('log_path')
        log_path = self.module.params.get('log_path')
        logger.setLevel(logging.DEBUG if log_to_file else logging.WARNING)
        logger.propagate = False

        formatter = logging.Formatter(
            '%(asctime)s %(levelname)s %(name)s [correlation_id=%(correlation_id)s]: %(message)s',
            datefmt='%Y-%m-%dT%H:%M:%S',
        )
        correlation_filter = _AzcollectionCorrelationFilter(self.correlation_id)

        if log_to_file:
            try:
                file_handler = SecureFileHandler(expanduser(log_path))
                file_handler.setLevel(logging.DEBUG)
                file_handler.setFormatter(formatter)
                file_handler.addFilter(correlation_filter)
                if getattr(self.module, 'no_log', False):
                    file_handler.addFilter(_AzcollectionIdsOnlyFilter())
                file_handler._azcollection_managed = True
                logger.addHandler(file_handler)
            except (OSError, PermissionError) as exc:
                self.module.warn("Unable to open azcollection log file '{0}': {1}".format(log_path, str(exc)))

        # No file handler: Python would print WARNING records to module stderr; NullHandler discards them.
        if not logger.handlers:
            logger.addHandler(logging.NullHandler())

        logger.info('module invocation correlation_id=%s', self.correlation_id, extra=dict(azcollection_ids_only=True))

    def deprecate(self, msg, version=None, collection_name='azure.azcollection'):
        self.module.deprecate(msg, version, collection_name=collection_name)

    def log(self, msg, pretty_print=False):
        if pretty_print:
            msg = json.dumps(msg, indent=4, sort_keys=True)
        self.module.debug(msg)
        self._log_masked(logging.DEBUG, msg)

    def validate_tags(self, tags):
        '''
        Check if tags dictionary contains string:string pairs.

        :param tags: dictionary of string:string pairs
        :return: None
        '''
        if not self.facts_module:
            if not isinstance(tags, dict):
                self.fail("Tags must be a dictionary of string:string values.")
            for key, value in tags.items():
                if not isinstance(value, str):
                    self.fail("Tags values must be strings. Found {0}:{1}".format(str(key), str(value)))

    def update_tags(self, tags):
        '''
        Call from the module to update metadata tags. Returns tuple
        with bool indicating if there was a change and dict of new
        tags to assign to the object.

        :param tags: metadata tags from the object
        :return: bool, dict
        '''
        tags = tags or dict()
        new_tags = copy.copy(tags) if isinstance(tags, dict) else dict()
        param_tags = self.module.params.get('tags') if isinstance(self.module.params.get('tags'), dict) else dict()
        append_tags = self.module.params.get('append_tags') if self.module.params.get('append_tags') is not None else True
        changed = False
        # check add or update
        for key, value in param_tags.items():
            if not new_tags.get(key) or new_tags[key] != value:
                changed = True
                new_tags[key] = value
        # check remove
        if not append_tags:
            for key, value in tags.items():
                if not param_tags.get(key):
                    new_tags.pop(key)
                    changed = True
        return changed, new_tags

    def has_tags(self, obj_tags, tag_list):
        '''
        Used in fact modules to compare object tags to list of parameter tags. Return true if list of parameter tags
        exists in object tags.

        :param obj_tags: dictionary of tags from an Azure object.
        :param tag_list: list of tag keys or tag key:value pairs
        :return: bool
        '''

        if not obj_tags and tag_list:
            return False

        if not tag_list:
            return True

        matches = 0
        result = False
        for tag in tag_list:
            tag_key = tag
            tag_value = None
            if ':' in tag:
                tag_key, tag_value = tag.split(':')
            if tag_value and obj_tags.get(tag_key) == tag_value:
                matches += 1
            elif not tag_value and obj_tags.get(tag_key):
                matches += 1
        if matches == len(tag_list):
            result = True
        return result

    def get_resource_group(self, resource_group):
        '''
        Fetch a resource group.

        :param resource_group: name of a resource group
        :return: resource group object
        '''
        try:
            return self.rm_client.resource_groups.get(resource_group)
        except Exception as exc:
            self.fail("Error retrieving resource group {0} - {1}".format(resource_group, str(exc)))

    def parse_resource_to_dict(self, resource):
        '''
        Return a dict of the give resource, which contains name and resource group.

        :param resource: It can be a resource name, id or a dict contains name and resource group.
        '''
        resource_dict = parse_resource_id(resource) if not isinstance(resource, dict) else resource
        resource_dict['resource_group'] = resource_dict.get('resource_group', self.resource_group)
        if 'subscription_id' in resource_dict:
            resource_dict['subscription_id'] = resource_dict['subscription_id']
        else:
            resource_dict['subscription_id'] = resource_dict.get('subscription', self.subscription_id)
        return resource_dict

    def serialize_obj(self, obj, class_name, enum_modules=None):
        '''
        Return a JSON representation of an Azure object.

        :param obj: Azure object
        :param class_name: Name of the object's class
        :param enum_modules: List of module names to build enum dependencies from.
        :return: serialized result
        '''
        return obj.as_dict()

    def get_poller_result(self, poller, wait=5):
        '''
        Consistent method of waiting on and retrieving results from Azure's long poller

        :param poller Azure poller object
        :return object resulting from the original request
        '''
        try:
            delay = wait
            while not poller.done():
                self.log("Waiting for {0} sec".format(delay))
                poller.wait(timeout=delay)
            return poller.result()
        except Exception as exc:
            self.log(str(exc))
            raise

    def get_multiple_pollers_results(self, pollers, wait=0.05):
        '''
        Consistent method of waiting on and retrieving results from multiple Azure's long poller

        :param pollers list of Azure poller object
        :param wait Period of time to wait for the long running operation to complete.
        :return list of object resulting from the original request
        '''

        def _continue_polling():
            return not all(poller.done() for poller in pollers)

        try:
            while _continue_polling():
                for poller in pollers:
                    if poller.done():
                        continue
                    self.log("Waiting for {0} sec".format(wait))
                    poller.wait(timeout=wait)
            return [poller.result() for poller in pollers]
        except Exception as exc:
            self.log(str(exc))
            raise

    def check_provisioning_state(self, azure_object, requested_state='present'):
        '''
        Check an Azure object's provisioning state. If something did not complete the provisioning
        process, then we cannot operate on it.

        :param azure_object An object such as a subnet, storageaccount, etc. Must have provisioning_state
                            and name attributes.
        :return None
        '''

        if hasattr(azure_object, 'properties') and hasattr(azure_object.properties, 'provisioning_state') and \
           hasattr(azure_object, 'name'):
            # resource group object fits this model
            if isinstance(azure_object.properties.provisioning_state, Enum):
                if azure_object.properties.provisioning_state.value != AZURE_SUCCESS_STATE and \
                   requested_state != 'absent':
                    self.fail("Error {0} has a provisioning state of {1}. Expecting state to be {2}.".format(
                              azure_object.name, azure_object.properties.provisioning_state, AZURE_SUCCESS_STATE))
                return
            if azure_object.properties.provisioning_state != AZURE_SUCCESS_STATE and \
               requested_state != 'absent':
                self.fail("Error {0} has a provisioning state of {1}. Expecting state to be {2}.".format(
                    azure_object.name, azure_object.properties.provisioning_state, AZURE_SUCCESS_STATE))
            return

        if hasattr(azure_object, 'provisioning_state') or not hasattr(azure_object, 'name'):
            if isinstance(azure_object.provisioning_state, Enum):
                if azure_object.provisioning_state.value != AZURE_SUCCESS_STATE and requested_state != 'absent':
                    self.fail("Error {0} has a provisioning state of {1}. Expecting state to be {2}.".format(
                        azure_object.name, azure_object.provisioning_state, AZURE_SUCCESS_STATE))
                return
            if azure_object.provisioning_state != AZURE_SUCCESS_STATE and requested_state != 'absent':
                self.fail("Error {0} has a provisioning state of {1}. Expecting state to be {2}.".format(
                    azure_object.name, azure_object.provisioning_state, AZURE_SUCCESS_STATE))

    def get_blob_service_client(self, resource_group_name, storage_account_name, auth_mode='key'):
        try:
            self.log("Getting storage account detail")
            account = self.storage_client.storage_accounts.get_properties(resource_group_name=resource_group_name, account_name=storage_account_name)
            if auth_mode == 'login' and self.azure_auth.credentials.get('credentials'):
                credential = self.azure_auth.credentials['credentials']
            elif (auth_mode == 'login' and self.azure_auth.credentials.get('tenant')
                  and self.azure_auth.credentials.get('client_id')
                  and self.azure_auth.credentials.get('secret')):
                credential = client_secret.ClientSecretCredential(tenant_id=self.azure_auth.credentials.get('tenant'),
                                                                  client_id=self.azure_auth.credentials.get('client_id'),
                                                                  client_secret=self.azure_auth.credentials.get('secret'))
            else:
                account_keys = self.storage_client.storage_accounts.list_keys(resource_group_name=resource_group_name, account_name=storage_account_name)
                credential = account_keys.keys_property[0].value
        except Exception as exc:
            self.fail("Error getting storage account detail for {0}: {1}".format(storage_account_name, str(exc)))

        try:
            self.log("Create blob service client")
            return BlobServiceClient(
                account_url=account.primary_endpoints.blob,
                credential=credential,
            )
        except Exception as exc:
            self.fail("Error creating blob service client for storage account {0} - {1}".format(storage_account_name, str(exc)))

    def _get_file_share_endpoint_credential(self, resource_group_name, storage_account_name):
        '''
        Resolve the file share data-plane endpoint and account-key credential for the
        given storage account. Used by the file-share directory/file helpers.
        '''
        try:
            account = self.storage_client.storage_accounts.get_properties(resource_group_name=resource_group_name,
                                                                          account_name=storage_account_name)
            account_keys = self.storage_client.storage_accounts.list_keys(resource_group_name=resource_group_name,
                                                                          account_name=storage_account_name)
        except Exception as exc:
            self.fail("Error getting storage account detail for {0}: {1}".format(storage_account_name, str(exc)))
        return account.primary_endpoints.file, account_keys.keys_property[0].value

    def get_share_directory_client(self, resource_group_name, storage_account_name, share_name, directory_path):
        '''
        Build a ShareDirectoryClient for the given directory path inside a file share,
        using the storage account key resolved from the management plane.
        '''
        account_url, credential = self._get_file_share_endpoint_credential(resource_group_name, storage_account_name)
        try:
            return ShareDirectoryClient(account_url=account_url,
                                        share_name=share_name,
                                        directory_path=directory_path,
                                        credential=credential)
        except Exception as exc:
            self.fail("Error creating share directory client for {0}/{1}/{2}: {3}".format(
                storage_account_name, share_name, directory_path, str(exc)))

    def get_share_client(self, resource_group_name, storage_account_name, share_name):
        '''
        Build a ShareClient for the given file share, using the storage account key
        resolved from the management plane.
        '''
        account_url, credential = self._get_file_share_endpoint_credential(resource_group_name, storage_account_name)
        try:
            return ShareClient(account_url=account_url,
                               share_name=share_name,
                               credential=credential)
        except Exception as exc:
            self.fail("Error creating share client for {0}/{1}: {2}".format(
                storage_account_name, share_name, str(exc)))

    def get_share_file_client(self, resource_group_name, storage_account_name, share_name, file_path):
        '''
        Build a ShareFileClient for the given file path inside a file share, using
        the storage account key resolved from the management plane.
        '''
        account_url, credential = self._get_file_share_endpoint_credential(resource_group_name, storage_account_name)
        try:
            return ShareFileClient(account_url=account_url,
                                   share_name=share_name,
                                   file_path=file_path,
                                   credential=credential)
        except Exception as exc:
            self.fail("Error creating share file client for {0}/{1}/{2}: {3}".format(
                storage_account_name, share_name, file_path, str(exc)))

    def create_default_pip(self, resource_group, location, public_ip_name, allocation_method='Dynamic', sku=None):
        '''
        Create a default public IP address <public_ip_name> to associate with a network interface.
        If a PIP address matching <public_ip_name> exists, return it. Otherwise, create one.

        :param resource_group: name of an existing resource group
        :param location: a valid azure location
        :param public_ip_name: base name to assign the public IP address
        :param allocation_method: one of 'Static' or 'Dynamic'
        :param sku: sku
        :return: PIP object
        '''
        pip = None

        self.log("Starting create_default_pip {0}".format(public_ip_name))
        self.log("Check to see if public IP {0} exists".format(public_ip_name))
        try:
            pip = self.network_client.public_ip_addresses.get(resource_group, public_ip_name)
        except Exception:
            pass

        if pip:
            self.log("Public ip {0} found.".format(public_ip_name))
            self.check_provisioning_state(pip)
            return pip

        params = self.network_models.PublicIPAddress(
            location=location,
            public_ip_allocation_method=allocation_method,
            sku=sku
        )
        self.log('Creating default public IP {0}'.format(public_ip_name))
        try:
            poller = self.network_client.public_ip_addresses.begin_create_or_update(resource_group, public_ip_name, params)
        except Exception as exc:
            self.fail("Error creating {0} - {1}".format(public_ip_name, str(exc)))

        return self.get_poller_result(poller)

    def create_default_securitygroup(self, resource_group, location, security_group_name, os_type, open_ports):
        '''
        Create a default security group <security_group_name> to associate with a network interface. If a security group matching
        <security_group_name> exists, return it. Otherwise, create one.

        :param resource_group: Resource group name
        :param location: azure location name
        :param security_group_name: base name to use for the security group
        :param os_type: one of 'Windows' or 'Linux'. Determins any default rules added to the security group.
        :param ssh_port: for os_type 'Linux' port used in rule allowing SSH access.
        :param rdp_port: for os_type 'Windows' port used in rule allowing RDP access.
        :return: security_group object
        '''
        group = None

        self.log("Create security group {0}".format(security_group_name))
        self.log("Check to see if security group {0} exists".format(security_group_name))
        try:
            group = self.network_client.network_security_groups.get(resource_group, security_group_name)
        except Exception:
            pass

        if group:
            self.log("Security group {0} found.".format(security_group_name))
            self.check_provisioning_state(group)
            return group

        parameters = self.network_models.NetworkSecurityGroup()
        parameters.location = location

        if open_ports is None:
            # Open default ports based on OS type
            if os_type == 'Linux':
                # add an inbound SSH rule
                parameters.security_rules = [
                    self.network_models.SecurityRule(protocol='Tcp',
                                                     source_address_prefix='*',
                                                     destination_address_prefix='*',
                                                     access='Allow',
                                                     direction='Inbound',
                                                     description='Allow SSH Access',
                                                     source_port_range='*',
                                                     destination_port_range='22',
                                                     priority=100,
                                                     name='SSH')
                ]
                parameters.location = location
            else:
                # for windows add inbound RDP and WinRM rules
                parameters.security_rules = [
                    self.network_models.SecurityRule(protocol='Tcp',
                                                     source_address_prefix='*',
                                                     destination_address_prefix='*',
                                                     access='Allow',
                                                     direction='Inbound',
                                                     description='Allow RDP port 3389',
                                                     source_port_range='*',
                                                     destination_port_range='3389',
                                                     priority=100,
                                                     name='RDP01'),
                    self.network_models.SecurityRule(protocol='Tcp',
                                                     source_address_prefix='*',
                                                     destination_address_prefix='*',
                                                     access='Allow',
                                                     direction='Inbound',
                                                     description='Allow WinRM HTTPS port 5986',
                                                     source_port_range='*',
                                                     destination_port_range='5986',
                                                     priority=101,
                                                     name='WinRM01'),
                ]
        else:
            # Open custom ports
            parameters.security_rules = []
            priority = 100
            for port in open_ports:
                priority += 1
                rule_name = "Rule_{0}".format(priority)
                parameters.security_rules.append(
                    self.network_models.SecurityRule(protocol='Tcp',
                                                     source_address_prefix='*',
                                                     destination_address_prefix='*',
                                                     access='Allow',
                                                     direction='Inbound',
                                                     source_port_range='*',
                                                     destination_port_range=str(port),
                                                     priority=priority,
                                                     name=rule_name)
                )

        self.log('Creating default security group {0}'.format(security_group_name))
        try:
            poller = self.network_client.network_security_groups.begin_create_or_update(resource_group,
                                                                                        security_group_name,
                                                                                        parameters)
        except Exception as exc:
            self.fail("Error creating default security rule {0} - {1}".format(security_group_name, str(exc)))

        return self.get_poller_result(poller)

    @staticmethod
    def _validation_ignore_callback(session, global_config, local_config, **kwargs):
        session.verify = False

    def get_api_profile(self, client_type_name, api_profile_name):
        profile_all_clients = AZURE_API_PROFILES.get(api_profile_name)

        if not profile_all_clients:
            raise KeyError("unknown Azure API profile: {0}".format(api_profile_name))

        profile_raw = profile_all_clients.get(client_type_name, None)

        if not profile_raw:
            self.module.warn("Azure API profile {0} does not define an entry for {1}".format(api_profile_name, client_type_name))

        if isinstance(profile_raw, dict):
            if not profile_raw.get('default_api_version'):
                raise KeyError("Azure API profile {0} does not define 'default_api_version'".format(api_profile_name))
            return profile_raw

        # wrap basic strings in a dict that just defines the default
        return dict(default_api_version=profile_raw)

    # The graphrbac has deprecated, migrate to msgraph
    # def get_graphrbac_client(self, tenant_id):
    #    cred = self.azure_auth.azure_credentials
    #    base_url = self.azure_auth._cloud_environment.endpoints.active_directory_graph_resource_id
    #    client = GraphRbacManagementClient(cred, tenant_id, base_url)
    #    return client

    def get_msgraph_client(self):
        auth_provider = AzureIdentityAuthenticationProvider(self.azure_auth.azure_credential_track2)
        cloud_mapping = {
            azure_cloud.AZURE_CHINA_CLOUD: NationalClouds.China,
            azure_cloud.AZURE_US_GOV_CLOUD: NationalClouds.US_GOV,
            azure_cloud.AZURE_GERMAN_CLOUD: NationalClouds.Germany
        }
        host = cloud_mapping.get(self._cloud_environment, NationalClouds.Global)
        client = GraphClientFactory.create_with_default_middleware(host=host)
        request_adapter = GraphRequestAdapter(auth_provider, client=client)
        return GraphServiceClient(self.azure_auth.azure_credential_track2, request_adapter=request_adapter)

    def get_mgmt_svc_client(self, client_type, base_url=None, api_version=None, suppress_subscription_id=False):
        self.log('Getting management service client {0}'.format(client_type.__name__))

        client_argspec = inspect.signature(client_type.__init__)

        if not base_url:
            # most things are resource_manager, don't make everyone specify
            base_url = self.azure_auth._cloud_environment.endpoints.resource_manager

        # https://github.com/Azure/msrestazure-for-python/pull/169
        # China's base_url doesn't end in a trailing slash, though others do,
        # and we need a trailing slash when generating credential_scopes below.
        if not base_url.endswith("/"):
            base_url += "/"

        mgmt_subscription_id = self.subscription_id

        # Some management clients do not take a subscription ID as parameters.
        if suppress_subscription_id:
            client_kwargs = dict(credential=self.azure_auth.azure_credential_track2, base_url=base_url, credential_scopes=[base_url + ".default"])
        else:
            client_kwargs = dict(credential=self.azure_auth.azure_credential_track2,
                                 subscription_id=mgmt_subscription_id, base_url=base_url, credential_scopes=[base_url + ".default"])

        api_profile_dict = {}

        if self.api_profile:
            api_profile_dict = self.get_api_profile(client_type.__name__, self.api_profile)

        # unversioned clients won't accept profile; only send it if necessary
        # clients without a version specified in the profile will use the default
        if api_profile_dict and 'profile' in client_argspec.parameters:
            client_kwargs['profile'] = api_profile_dict

        # If the client doesn't accept api_version, it's unversioned.
        # If it does, favor explicitly-specified api_version, fall back to api_profile
        if 'api_version' in client_argspec.parameters:
            profile_default_version = api_profile_dict.get('default_api_version', None)
            if api_version or profile_default_version:
                client_kwargs['api_version'] = api_version or profile_default_version
                if 'profile' in client_kwargs:
                    # remove profile; only pass API version if specified
                    client_kwargs.pop('profile')

        client = client_type(**client_kwargs)

        # FUTURE: remove this once everything exposes models directly (eg, containerinstance)
        try:
            getattr(client, "models")
        except AttributeError:
            def _ansible_get_models(self, *arg, **kwarg):
                return self._ansible_models

            try:
                setattr(client, '_ansible_models', importlib.import_module(client_type.__module__).models)
            except AttributeError:
                if hasattr(importlib.import_module(client_type.__module__), '_modeles'):
                    setattr(client, '_ansible_models', importlib.import_module(client_type.__module__)._models)
                else:
                    pass
            client.models = types.MethodType(_ansible_get_models, client)

        client._config.user_agent_policy = self.add_user_agent(client._config.user_agent_policy)

        if self.azure_auth._cert_validation_mode == 'ignore':
            client._config.session_configuration_callback = self._validation_ignore_callback

        return client

    def add_user_agent(self, config):
        # Add user agent for Ansible
        config.add_user_agent(ANSIBLE_USER_AGENT)
        # Add user agent when running from Cloud Shell
        if CLOUDSHELL_USER_AGENT_KEY in os.environ:
            config.add_user_agent(os.environ[CLOUDSHELL_USER_AGENT_KEY])
        # Add user agent when running from VSCode extension
        if VSCODEEXT_USER_AGENT_KEY in os.environ:
            config.add_user_agent(os.environ[VSCODEEXT_USER_AGENT_KEY])
        return config

    def generate_sas_token(self, **kwags):
        base_url = kwags.get('base_url', None)
        expiry = kwags.get('expiry', time() + 3600)
        key = kwags.get('key', None)
        policy = kwags.get('policy', None)
        url = quote_plus(base_url)
        ttl = int(expiry)
        sign_key = '{0}\n{1}'.format(url, ttl)
        signature = b64encode(HMAC(b64decode(key), sign_key.encode('utf-8'), sha256).digest())
        result = {
            'sr': url,
            'sig': signature,
            'se': str(ttl),
        }
        if policy:
            result['skn'] = policy
        return 'SharedAccessSignature ' + urlencode(result)

    def get_subnet_detail(self, subnet_id):
        vnet_detail = subnet_id.split('/Microsoft.Network/virtualNetworks/')[1].split('/subnets/')
        return dict(
            resource_group=subnet_id.split('resourceGroups/')[1].split('/')[0],
            vnet_name=vnet_detail[0],
            subnet_name=vnet_detail[1],
        )

    # passthru methods to AzureAuth instance for backcompat
    @property
    def credentials(self):
        return self.azure_auth.credentials

    @property
    def _cloud_environment(self):
        return self.azure_auth._cloud_environment

    @property
    def subscription_id(self):
        return self.azure_auth.subscription_id

    @property
    def storage_client(self):
        self.log('Getting storage client...')
        if not self._storage_client:
            self._storage_client = self.get_mgmt_svc_client(StorageManagementClient,
                                                            base_url=self._cloud_environment.endpoints.resource_manager,
                                                            api_version='2025-08-01')
        return self._storage_client

    @property
    def storage_models(self):
        return StorageModels

    @property
    def authorization_client(self):
        self.log('Getting authorization client...')
        if not self._authorization_client:
            self._authorization_client = self.get_mgmt_svc_client(AuthorizationManagementClient,
                                                                  base_url=self._cloud_environment.endpoints.resource_manager,
                                                                  api_version='2020-04-01-preview')
        return self._authorization_client

    @property
    def authorization_models(self):
        return AuthorizationManagementClient.models('2020-04-01-preview')

    @property
    def msi_client(self):
        self.log('Getting Managed Service Identity client...')
        if not self._msi_client:
            self._msi_client = self.get_mgmt_svc_client(ManagedServiceIdentityClient,
                                                        base_url=self._cloud_environment.endpoints.resource_manager,
                                                        api_version='2024-11-30')
        return self._msi_client

    @property
    def subscription_client(self):
        self.log('Getting subscription client...')
        if not self._subscription_client:
            self._subscription_client = self.get_mgmt_svc_client(SubscriptionClient,
                                                                 base_url=self._cloud_environment.endpoints.resource_manager,
                                                                 suppress_subscription_id=True,
                                                                 api_version='2022-12-01')
        return self._subscription_client

    @property
    def subscription_models(self):
        return SubscriptionClient.models("2022-12-01")

    @property
    def management_groups_client(self):
        self.log('Getting Management Groups client...')
        if not self._management_group_client:
            self._management_group_client = self.get_mgmt_svc_client(ManagementGroupsClient,
                                                                     base_url=self._cloud_environment.endpoints.resource_manager,
                                                                     suppress_subscription_id=True,
                                                                     api_version='2020-05-01')
        return self._management_group_client

    @property
    def network_client(self):
        self.log('Getting network client')
        if not self._network_client:
            self._network_client = self.get_mgmt_svc_client(NetworkManagementClient,
                                                            base_url=self._cloud_environment.endpoints.resource_manager,
                                                            api_version='2024-01-01')
        return self._network_client

    @property
    def network_models(self):
        self.log("Getting network models...")
        return NetworkModels

    @property
    def rm_client(self):
        self.log('Getting resource manager client')
        if not self._resource_client:
            self._resource_client = self.get_mgmt_svc_client(ResourceManagementClient,
                                                             base_url=self._cloud_environment.endpoints.resource_manager,
                                                             api_version='2022-09-01')
        return self._resource_client

    @property
    def rm_models(self):
        self.log("Getting resource manager models")
        return ResourceManagementClient.models("2022-09-01")

    @property
    def image_client(self):
        self.log('Getting compute image client')
        if not self._image_client:
            self._image_client = self.get_mgmt_svc_client(ComputeManagementClient,
                                                          base_url=self._cloud_environment.endpoints.resource_manager,
                                                          api_version='2024-07-01')
        return self._image_client

    @property
    def image_models(self):
        self.log("Getting compute image models")
        return ComputeManagementClient.models("2024-07-01")

    @property
    def compute_client(self):
        self.log('Getting compute client')
        if not self._compute_client:
            self._compute_client = self.get_mgmt_svc_client(ComputeManagementClient,
                                                            base_url=self._cloud_environment.endpoints.resource_manager,
                                                            api_version='2024-07-01')
        return self._compute_client

    @property
    def compute_models(self):
        self.log("Getting compute models")
        return ComputeManagementClient.models("2024-07-01")

    @property
    def disk_client(self):
        self.log('Getting disk client')
        if not self._disk_client:
            self._disk_client = self.get_mgmt_svc_client(ComputeManagementClient,
                                                         base_url=self._cloud_environment.endpoints.resource_manager,
                                                         api_version='2023-04-02')
        return self._disk_client

    @property
    def disk_models(self):
        self.log("Getting disk models")
        return ComputeManagementClient.models("2023-04-02")

    @property
    def image_version_client(self):
        self.log('Getting gallery image version client')
        if not self._image_version_client:
            self._image_version_client = self.get_mgmt_svc_client(ComputeManagementClient,
                                                                  base_url=self._cloud_environment.endpoints.resource_manager,
                                                                  api_version='2023-07-03')
        return self._image_version_client

    @property
    def image_version_models(self):
        self.log("Getting image version models")
        return ComputeManagementClient.models("2023-07-03")

    @property
    def multi_disk_client(self):
        self.log('Getting disk client')
        if not self._multi_disk_client:
            self._multi_disk_client = self.get_mgmt_svc_client(ComputeManagementClient,
                                                               base_url=self._cloud_environment.endpoints.resource_manager,
                                                               api_version='2021-04-01')
        return self._multi_disk_client

    @property
    def multi_disk_models(self):
        self.log("Getting disk models")
        return ComputeManagementClient.models("2021-04-01")

    @property
    def diskencryptionset_client(self):
        self.log('Getting diskencryptionset client')
        base_url = self._cloud_environment.endpoints.resource_manager
        if not self._diskencryptionset_client:
            self._diskencryptionset_client = self.get_mgmt_svc_client(ComputeManagementClient,
                                                                      base_url=base_url,
                                                                      api_version='2024-03-02')
        return self._diskencryptionset_client

    @property
    def diskencryptionset_models(self):
        self.log("Getting compute models")
        return ComputeManagementClient.models("2024-03-02")

    @property
    def dns_client(self):
        self.log('Getting dns client')
        if not self._dns_client:
            self._dns_client = self.get_mgmt_svc_client(DnsManagementClient,
                                                        base_url=self._cloud_environment.endpoints.resource_manager,
                                                        api_version='2023-07-01-preview')
        return self._dns_client

    @property
    def dns_models(self):
        self.log("Getting dns models...")
        return DnsManagementClient.models('2023-07-01-preview')

    @property
    def private_dns_client(self):
        self.log('Getting private dns client')
        if not self._private_dns_client:
            self._private_dns_client = self.get_mgmt_svc_client(
                PrivateDnsManagementClient,
                base_url=self._cloud_environment.endpoints.resource_manager)
        return self._private_dns_client

    @property
    def private_dns_models(self):
        self.log('Getting private dns models')
        return PrivateDnsModels

    @property
    def web_client(self):
        self.log('Getting web client')
        if not self._web_client:
            self._web_client = self.get_mgmt_svc_client(WebSiteManagementClient,
                                                        base_url=self._cloud_environment.endpoints.resource_manager,
                                                        api_version='2023-12-01')
        return self._web_client

    @property
    def containerservicefleet_client(self):
        self.log('Getting container service fleet client')
        if not self._containerservicefleet_client:
            self._containerservicefleet_client = self.get_mgmt_svc_client(
                ContainerServiceFleetMgmtClient,
                base_url=self._cloud_environment.endpoints.resource_manager)
        return self._containerservicefleet_client

    @property
    def managedcluster_models(self):
        self.log("Getting container service models")
        return ContainerServiceModels

    @property
    def managedcluster_client(self):
        self.log('Getting container service client')
        if not self._managedcluster_client:
            self._managedcluster_client = self.get_mgmt_svc_client(ContainerServiceClient,
                                                                   base_url=self._cloud_environment.endpoints.resource_manager)
        return self._managedcluster_client

    @property
    def sql_client(self):
        self.log('Getting SQL client')
        if not self._sql_client:
            self._sql_client = self.get_mgmt_svc_client(SqlManagementClient,
                                                        base_url=self._cloud_environment.endpoints.resource_manager)
        return self._sql_client

    @property
    def postgresql_flexible_client(self):
        self.log('Getting PostgreSQL client')
        if not self._postgresql_flexible_client:
            self._postgresql_flexible_client = self.get_mgmt_svc_client(PostgreSQLFlexibleManagementClient,
                                                                        base_url=self._cloud_environment.endpoints.resource_manager,
                                                                        api_version='2025-08-01')
        return self._postgresql_flexible_client

    @property
    def mysql_flexible_client(self):
        self.log('Getting MySQL Flexible client')
        if not self._mysql_flexible_client:
            self._mysql_flexible_client = self.get_mgmt_svc_client(MySQLFlexibleManagementClient,
                                                                   base_url=self._cloud_environment.endpoints.resource_manager,
                                                                   api_version='2024-08-01')
        return self._mysql_flexible_client

    @property
    def containerregistry_client(self):
        self.log('Getting container registry mgmt client')
        if not self._containerregistry_client:
            self._containerregistry_client = self.get_mgmt_svc_client(ContainerRegistryManagementClient,
                                                                      base_url=self._cloud_environment.endpoints.resource_manager,
                                                                      api_version='2021-09-01')

        return self._containerregistry_client

    @property
    def containerregistrytoken_client(self):
        self.log('Getting container registry token mgmt client')
        if not self._containerregistrytoken_client:
            self._containerregistrytoken_client = self.get_mgmt_svc_client(ContainerRegistryManagementClient,
                                                                           base_url=self._cloud_environment.endpoints.resource_manager,
                                                                           api_version='2023-07-01')

        return self._containerregistrytoken_client

    @property
    def containerinstance_client(self):
        self.log('Getting container instance mgmt client')
        if not self._containerinstance_client:
            self._containerinstance_client = self.get_mgmt_svc_client(ContainerInstanceManagementClient,
                                                                      base_url=self._cloud_environment.endpoints.resource_manager,
                                                                      api_version='2023-05-01')

        return self._containerinstance_client

    @property
    def containerapps_client(self):
        self.log('Getting Container Apps client')
        if not self._containerapps_client:
            self._containerapps_client = self.get_mgmt_svc_client(ContainerAppsAPIClient,
                                                                  base_url=self._cloud_environment.endpoints.resource_manager)
        return self._containerapps_client

    @property
    def marketplace_client(self):
        self.log('Getting marketplace agreement client')
        if not self._marketplace_client:
            self._marketplace_client = self.get_mgmt_svc_client(MarketplaceOrderingAgreements,
                                                                base_url=self._cloud_environment.endpoints.resource_manager)
        return self._marketplace_client

    @property
    def traffic_manager_management_client(self):
        self.log('Getting traffic manager client')
        if not self._traffic_manager_management_client:
            self._traffic_manager_management_client = self.get_mgmt_svc_client(TrafficManagerManagementClient,
                                                                               base_url=self._cloud_environment.endpoints.resource_manager)
        return self._traffic_manager_management_client

    @property
    def monitor_autoscale_settings_client(self):
        self.log('Getting monitor client for autoscale_settings')
        if not self._monitor_autoscale_settings_client:
            self._monitor_autoscale_settings_client = self.get_mgmt_svc_client(MonitorManagementClient,
                                                                               base_url=self._cloud_environment.endpoints.resource_manager,
                                                                               api_version="2022-10-01")
        return self._monitor_autoscale_settings_client

    @property
    def monitor_log_profiles_client(self):
        self.log('Getting monitor client for log_profiles')
        if not self._monitor_log_profiles_client:
            self._monitor_log_profiles_client = self.get_mgmt_svc_client(MonitorManagementClient,
                                                                         base_url=self._cloud_environment.endpoints.resource_manager,
                                                                         api_version="2016-03-01")
        return self._monitor_log_profiles_client

    @property
    def monitor_diagnostic_settings_client(self):
        self.log('Getting monitor client for diagnostic_settings')
        if not self._monitor_diagnostic_settings_client:
            self._monitor_diagnostic_settings_client = self.get_mgmt_svc_client(MonitorManagementClient,
                                                                                base_url=self._cloud_environment.endpoints.resource_manager,
                                                                                api_version="2021-05-01-preview")
        return self._monitor_diagnostic_settings_client

    @property
    def monitor_management_client_action_groups(self):
        self.log('Getting monitor client for diagnostic_settings')
        if not self._monitor_management_client_action_groups:
            self._monitor_management_client_action_groups = self.get_mgmt_svc_client(MonitorManagementClient,
                                                                                     base_url=self._cloud_environment.endpoints.resource_manager,
                                                                                     api_version='2023-01-01')
        return self._monitor_management_client_action_groups

    @property
    def monitor_management_client_activity_log_alerts(self):
        self.log('Getting monitor client for diagnostic_settings')
        if not self._monitor_management_client_activity_log_alerts:
            self._monitor_management_client_activity_log_alerts = self.get_mgmt_svc_client(MonitorManagementClient,
                                                                                           base_url=self._cloud_environment.endpoints.resource_manager,
                                                                                           api_version='2020-10-01')
        return self._monitor_management_client_activity_log_alerts

    @property
    def monitor_management_client_data_collection_rules(self):
        self.log('Getting monitor client for diagnostic_settings')
        if not self._monitor_data_collection_rules_client:
            self._monitor_data_collection_rules_client = self.get_mgmt_svc_client(MonitorManagementClient,
                                                                                  base_url=self._cloud_environment.endpoints.resource_manager,
                                                                                  api_version='2022-06-01')
        return self._monitor_data_collection_rules_client

    @property
    def monitor_management_client_metric_alerts(self):
        self.log('Getting monitor client for diagnostic_settings')
        if not self._monitor_management_client_metric_alerts:
            self._monitor_management_client_metric_alerts = self.get_mgmt_svc_client(MonitorManagementClient,
                                                                                     base_url=self._cloud_environment.endpoints.resource_manager,
                                                                                     api_version='2018-03-01')
        return self._monitor_management_client_metric_alerts

    @property
    def monitor_management_client_scheduled_query_rules(self):
        self.log('Getting monitor client for scheduled query rules')
        if not self._monitor_management_client_scheduled_query_rules:
            self._monitor_management_client_scheduled_query_rules = self.get_mgmt_svc_client(MonitorManagementClient,
                                                                                             base_url=self._cloud_environment.endpoints.resource_manager,
                                                                                             api_version='2018-04-16')
        return self._monitor_management_client_scheduled_query_rules

    @property
    def log_analytics_client(self):
        self.log('Getting log analytics client')
        if not self._log_analytics_client:
            self._log_analytics_client = self.get_mgmt_svc_client(LogAnalyticsManagementClient,
                                                                  base_url=self._cloud_environment.endpoints.resource_manager)
        return self._log_analytics_client

    @property
    def log_analytics_models(self):
        self.log('Getting log analytics models')
        return LogAnalyticsModels

    @property
    def servicebus_client(self):
        self.log('Getting servicebus client')
        if not self._servicebus_client:
            self._servicebus_client = self.get_mgmt_svc_client(ServiceBusManagementClient,
                                                               api_version="2022-10-01-preview",
                                                               base_url=self._cloud_environment.endpoints.resource_manager)
        return self._servicebus_client

    @property
    def servicebus_models(self):
        return ServiceBusManagementClient.models("2022-10-01-preview")

    @property
    def automation_client(self):
        self.log('Getting automation client')
        if not self._automation_client:
            self._automation_client = self.get_mgmt_svc_client(AutomationClient,
                                                               base_url=self._cloud_environment.endpoints.resource_manager)
        return self._automation_client

    @property
    def automation_models(self):
        return AutomationModel

    @property
    def IoThub_client(self):
        self.log('Getting iothub client')
        if not self._IoThub_client:
            self._IoThub_client = self.get_mgmt_svc_client(IotHubClient,
                                                           api_version='2023-06-30-preview',
                                                           base_url=self._cloud_environment.endpoints.resource_manager)
        return self._IoThub_client

    @property
    def IoThub_models(self):
        return IoTHubModels

    @property
    def lock_client(self):
        self.log('Getting lock client')
        if not self._lock_client:
            self._lock_client = self.get_mgmt_svc_client(ManagementLockClient,
                                                         base_url=self._cloud_environment.endpoints.resource_manager,
                                                         api_version='2016-09-01')
        return self._lock_client

    @property
    def policy_client(self):
        self.log('Getting policy client')
        if not self._policy_client:
            self._policy_client = self.get_mgmt_svc_client(PolicyClient,
                                                           base_url=self._cloud_environment.endpoints.resource_manager,
                                                           api_version=PolicyClient.DEFAULT_API_VERSION)
        return self._policy_client

    @property
    def lock_models(self):
        self.log("Getting lock models")
        return ManagementLockClient.models('2016-09-01')

    @property
    def recovery_services_client(self):
        self.log('Getting recovery services client')
        if not self._recovery_services_client:
            self._recovery_services_client = self.get_mgmt_svc_client(RecoveryServicesClient,
                                                                      base_url=self._cloud_environment.endpoints.resource_manager)
        return self._recovery_services_client

    @property
    def recovery_services_legacy_client(self):
        # Vaults created or updated with this api-version keep accepting soft delete changes from
        # azure_rm_recoveryservicesvaultconfig, newer api-versions switch the vault to the vault API.
        # RecoveryServicesClient takes api_version through **kwargs, which get_mgmt_svc_client does not forward.
        self.log('Getting recovery services legacy client')
        if not self._recovery_services_legacy_client:
            self._recovery_services_legacy_client = self.get_mgmt_svc_client(RecoveryServicesClient,
                                                                             base_url=self._cloud_environment.endpoints.resource_manager)
            self._recovery_services_legacy_client._config.api_version = '2020-02-02'
        return self._recovery_services_legacy_client

    @property
    def recovery_services_backup_client(self):
        self.log('Getting recovery services backup client')
        if not self._recovery_services_backup_client:
            self._recovery_services_backup_client = self.get_mgmt_svc_client(RecoveryServicesBackupClient,
                                                                             base_url=self._cloud_environment.endpoints.resource_manager)
        return self._recovery_services_backup_client

    @property
    def dataprotection_client(self):
        self.log('Getting data protection client')
        if not self._dataprotection_client:
            self._dataprotection_client = self.get_mgmt_svc_client(DataProtectionMgmtClient,
                                                                   base_url=self._cloud_environment.endpoints.resource_manager)
        return self._dataprotection_client

    @property
    def redisenterprise_client(self):
        self.log('Getting redis enterprise client')
        if not self._redisenterprise_client:
            self._redisenterprise_client = self.get_mgmt_svc_client(RedisEnterpriseManagementClient,
                                                                    base_url=self._cloud_environment.endpoints.resource_manager)
        return self._redisenterprise_client

    @property
    def recovery_services_backup_models(self):
        return RecoveryServicesBackupModels

    @property
    def search_client(self):
        self.log('Getting search client...')
        if not self._search_client:
            self._search_client = self.get_mgmt_svc_client(SearchManagementClient,
                                                           base_url=self._cloud_environment.endpoints.resource_manager,
                                                           api_version='2024-06-01-preview')
        return self._search_client

    @property
    def notification_hub_client(self):
        self.log('Getting notification hub client')
        if not self._notification_hub_client:
            self._notification_hub_client = self.get_mgmt_svc_client(
                NotificationHubsManagementClient,
                base_url=self._cloud_environment.endpoints.resource_manager,
                api_version='2023-09-01')
        return self._notification_hub_client

    @property
    def event_hub_client(self):
        self.log('Getting event hub client')
        if not self._event_hub_client:
            self._event_hub_client = self.get_mgmt_svc_client(
                EventHubManagementClient,
                base_url=self._cloud_environment.endpoints.resource_manager,
                api_version='2024-01-01')
        return self._event_hub_client

    @property
    def datafactory_client(self):
        self.log('Getting datafactory client...')
        if not self._datafactory_client:
            self._datafactory_client = self.get_mgmt_svc_client(DataFactoryManagementClient,
                                                                base_url=self._cloud_environment.endpoints.resource_manager)
        return self._datafactory_client

    @property
    def datafactory_model(self):
        return DataFactoryModel

    @property
    def batch_account_client(self):
        self.log('Getting batch account client...')
        if not self._batch_account_client:
            self._batch_account_client = self.get_mgmt_svc_client(BatchManagementClient,
                                                                  base_url=self._cloud_environment.endpoints.resource_manager)
        return self._batch_account_client

    @property
    def resourcehealth_client(self):
        self.log('Getting resource health client...')
        if not self._resourcehealth_client:
            self._resourcehealth_client = self.get_mgmt_svc_client(ResourceHealthMgmtClient,
                                                                   base_url=self._cloud_environment.endpoints.resource_manager)
        return self._resourcehealth_client

    @property
    def batch_account_model(self):
        return BatchManagementModel

    @property
    def cdn_client(self):
        self.log('Getting cdn client...')
        if not self._cdn_client:
            self._cdn_client = self.get_mgmt_svc_client(CdnManagementClient,
                                                        base_url=self._cloud_environment.endpoints.resource_manager,
                                                        api_version='2024-02-01')
        return self._cdn_client

    @property
    def hybrid_compute_management_client(self):
        self.log('Getting hybrid compute management client...')
        if not self._hybrid_compute_management_client:
            self._hybrid_compute_management_client = self.get_mgmt_svc_client(HybridComputeManagementClient,
                                                                              base_url=self._cloud_environment.endpoints.resource_manager)
        return self._hybrid_compute_management_client

    @property
    def cognitive_services_management_client(self):
        self.log('Getting cognitive services management client...')
        if not self._cognitive_services_management_client:
            self._cognitive_services_management_client = self.get_mgmt_svc_client(
                CognitiveServicesManagementClient,
                base_url=self._cloud_environment.endpoints.resource_manager
            )
        return self._cognitive_services_management_client

    @property
    def databricks_client(self):
        self.log('Getting databricks client')
        if not self._databricks_client:
            self._databricks_client = self.get_mgmt_svc_client(AzureDatabricksManagementClient,
                                                               base_url=self._cloud_environment.endpoints.resource_manager)
        return self._databricks_client

    @property
    def databricks_models(self):
        self.log('Getting databricks models')
        return DatabricksModels

    @property
    def cosmosdb_client(self):
        self.log('Getting cosmosdb client...')
        if not self._cosmosdb_client:
            self._cosmosdb_client = self.get_mgmt_svc_client(CosmosDBManagementClient,
                                                             base_url=self._cloud_environment.endpoints.resource_manager)
        return self._cosmosdb_client

    @property
    def managedapplication_client(self):
        self.log('Getting managed application client')
        if not self._managedapplication_client:
            self._managedapplication_client = self.get_mgmt_svc_client(ApplicationClient,
                                                                       base_url=self._cloud_environment.endpoints.resource_manager)
        return self._managedapplication_client

    @property
    def managedapplication_models(self):
        self.log('Getting managed application models')
        return ManagedApplicationModels

    @property
    def synapse_client(self):
        self.log('Getting synapse client...')
        if not self._synapse_client:
            self._synapse_client = self.get_mgmt_svc_client(SynapseManagementClient,
                                                            base_url=self._cloud_environment.endpoints.resource_manager)
        return self._synapse_client


class AzureRMAuthException(Exception):
    pass


class AzureRMAuth(object):
    _cloud_environment = None
    _adfs_authority_url = None

    def __init__(self, auth_source=None, profile=None, subscription_id=None, client_id=None, secret=None,
                 tenant=None, ad_user=None, password=None, cloud_environment='AzureCloud', cert_validation_mode='validate',
                 api_profile='latest', adfs_authority_url=None, fail_impl=None, is_ad_resource=False,
                 x509_certificate_path=None, thumbprint=None, oidc_token=None, oidc_token_file_path=None, track1_cred=False,
                 disable_instance_discovery=False , **kwargs):

        if fail_impl:
            self._fail_impl = fail_impl
        else:
            self._fail_impl = self._default_fail_impl
        self.is_ad_resource = is_ad_resource

        # authenticate
        self.credentials = self._get_credentials(
            auth_source=auth_source,
            profile=profile,
            subscription_id=subscription_id,
            client_id=client_id,
            secret=secret,
            tenant=tenant,
            ad_user=ad_user,
            password=password,
            cloud_environment=cloud_environment,
            cert_validation_mode=cert_validation_mode,
            api_profile=api_profile,
            adfs_authority_url=adfs_authority_url,
            x509_certificate_path=x509_certificate_path,
            thumbprint=thumbprint,
            disable_instance_discovery=disable_instance_discovery,
            oidc_token=oidc_token,
            oidc_token_file_path=oidc_token_file_path)

        if not self.credentials:
            self.fail("Failed to get credentials. Either pass as parameters, set environment variables, "
                      "define a profile in ~/.azure/credentials, or log in with Azure CLI (`az login`).")

        # cert validation mode precedence: module-arg, credential profile, env, "validate"
        self._cert_validation_mode = cert_validation_mode or \
            self.credentials.get('cert_validation_mode') or \
            self._get_env('cert_validation_mode') or \
            'validate'

        if self._cert_validation_mode not in ['validate', 'ignore']:
            self.fail('invalid cert_validation_mode: {0}'.format(self._cert_validation_mode))

        # Disable instance discovery: module-arg, credential profile, env, "False"
        self._disable_instance_discovery = disable_instance_discovery or \
            self.credentials.get('disable_instance_discovery') or \
            self._get_env('disable_instance_discovery') or \
            False

        # if cloud_environment specified, look up/build Cloud object
        raw_cloud_env = self.credentials.get('cloud_environment')
        if self.credentials.get('credentials') is not None and raw_cloud_env is not None:
            self._cloud_environment = raw_cloud_env
        elif not raw_cloud_env:
            self._cloud_environment = azure_cloud.AZURE_PUBLIC_CLOUD  # SDK default
        else:
            # try to look up "well-known" values via the name attribute on azure_cloud members
            all_clouds = [x[1] for x in inspect.getmembers(azure_cloud) if isinstance(x[1], azure_cloud.Cloud)]
            matched_clouds = [x for x in all_clouds if x.name == raw_cloud_env]
            if len(matched_clouds) == 1:
                self._cloud_environment = matched_clouds[0]
            elif len(matched_clouds) > 1:
                self.fail("Azure SDK failure: more than one cloud matched for cloud_environment name '{0}'".format(raw_cloud_env))
            else:
                if not urlparse.urlparse(raw_cloud_env).scheme:
                    self.fail("cloud_environment must be an endpoint discovery URL or one of {0}".format([x.name for x in all_clouds]))
                try:
                    self._cloud_environment = self._get_cloud_from_metadata_endpoint(raw_cloud_env)
                except Exception as e:
                    self.fail("cloud_environment {0} could not be resolved: {1}".format(raw_cloud_env, e.message), exception=traceback.format_exc())

        if self.credentials.get('subscription_id', None) is None and not self.is_ad_resource:
            self.fail("Credentials did not include a subscription_id value.")
        self.log("setting subscription_id")
        self.subscription_id = self.credentials.get('subscription_id')

        # get authentication authority
        # for adfs, user could pass in authority or not.
        # for others, use default authority from cloud environment
        if self.credentials.get('adfs_authority_url') is None:
            self._adfs_authority_url = self._cloud_environment.endpoints.active_directory
        else:
            self._adfs_authority_url = self.credentials.get('adfs_authority_url')

        if self.credentials.get('auth_source') == 'msi':
            # MSI Credentials
            self.azure_credential_track2 = self.credentials['credentials']
        elif self.credentials.get('credentials') is not None:
            # AzureCLI credentials
            self.azure_credential_track2 = self.credentials['credentials']
        # OIDC direct token
        elif self.credentials.get('client_id') is not None and \
                self.credentials.get('tenant') is not None and \
                self.credentials.get('oidc_token') is not None:
            token = self.credentials['oidc_token']

            def _load_assertion():
                return token

            self.azure_credential_track2 = ClientAssertionCredential(tenant_id=self.credentials['tenant'],
                                                                     client_id=self.credentials['client_id'],
                                                                     func=_load_assertion,
                                                                     authority=self._adfs_authority_url,
                                                                     disable_instance_discovery=self._disable_instance_discovery)
        # OIDC token file
        elif self.credentials.get('client_id') is not None and \
                self.credentials.get('tenant') is not None and \
                self.credentials.get('oidc_token_file_path') is not None:
            token_file = self.credentials['oidc_token_file_path']

            if not os.path.exists(token_file):
                self.fail(f"The specified OIDC token file does not exist: {token_file}")

            def _load_assertion():
                with open(token_file) as f:
                    return f.read()

            self.azure_credential_track2 = ClientAssertionCredential(tenant_id=self.credentials['tenant'],
                                                                     client_id=self.credentials['client_id'],
                                                                     func=_load_assertion,
                                                                     authority=self._adfs_authority_url,
                                                                     disable_instance_discovery=self._disable_instance_discovery)

        elif self.credentials.get('client_id') is not None and \
                self.credentials.get('secret') is not None and \
                self.credentials.get('tenant') is not None:
            self.azure_credential_track2 = client_secret.ClientSecretCredential(client_id=self.credentials['client_id'],
                                                                                client_secret=self.credentials['secret'],
                                                                                tenant_id=self.credentials['tenant'],
                                                                                authority=self._adfs_authority_url,
                                                                                disable_instance_discovery=self._disable_instance_discovery)

        elif self.credentials.get('client_id') is not None and \
                self.credentials.get('tenant') is not None and \
                self.credentials.get('thumbprint') is not None and \
                self.credentials.get('x509_certificate_path') is not None:
            self.azure_credential_track2 = certificate.CertificateCredential(tenant_id=self.credentials['tenant'],
                                                                             client_id=self.credentials['client_id'],
                                                                             certificate_path=self.credentials['x509_certificate_path'],
                                                                             authority=self._adfs_authority_url,
                                                                             disable_instance_discovery=self._disable_instance_discovery)

        elif self.credentials.get('ad_user') is not None and \
                self.credentials.get('password') is not None and \
                self.credentials.get('client_id') is not None and \
                self.credentials.get('tenant') is not None:
            self.azure_credential_track2 = user_password.UsernamePasswordCredential(username=self.credentials['ad_user'],
                                                                                    password=self.credentials['password'],
                                                                                    tenant_id=self.credentials.get('tenant'),
                                                                                    client_id=self.credentials.get('client_id'),
                                                                                    authority=self._adfs_authority_url,
                                                                                    disable_instance_discovery=self._disable_instance_discovery)

        elif self.credentials.get('ad_user') is not None and self.credentials.get('password') is not None:
            client_id = self.credentials.get('client_id')
            if client_id is None:
                client_id = '04b07795-8ddb-461a-bbee-02f9e1bf7b46'
            self.azure_credential_track2 = user_password.UsernamePasswordCredential(username=self.credentials['ad_user'],
                                                                                    password=self.credentials['password'],
                                                                                    tenant_id=self.credentials.get('tenant', 'organizations'),
                                                                                    client_id=client_id,
                                                                                    authority=self._adfs_authority_url,
                                                                                    disable_instance_discovery=self._disable_instance_discovery)

        else:
            self.fail("Failed to authenticate with provided credentials. Some attributes were missing. \n\n"
                      "Supported authentication methods: \n"
                      "- Workload identity (OIDC) token: client_id, tenant, and oidc_token\n"
                      "- Workload identity (OIDC) token file: client_id, tenant, and oidc_token_file_path\n"
                      "- Service principal with client secret: client_id, tenant, secret\n"
                      "- Service principal with certificate: client_id, tenant, x509_certificate_path\n"
                      "- Username/password authentication: ad_user, password\n"
                      "- Azure CLI authentication: run `az_login`.\n")

    def fail(self, msg, exception=None, **kwargs):
        self._fail_impl(msg)

    def _default_fail_impl(self, msg, exception=None, **kwargs):
        raise AzureRMAuthException(msg)

    def _get_env(self, module_key, default=None):
        "Read envvar matching module parameter, honouring fallback aliases."
        value = os.environ.get(AZURE_CREDENTIAL_ENV_MAPPING[module_key])
        if value is None:
            fallback_name = AZURE_CREDENTIAL_ENV_MAPPING_FALLBACK.get(module_key)
            if fallback_name:
                value = os.environ.get(fallback_name)
        return value if value is not None else default

    def _get_profile(self, profile="default", subscription_id=None):
        path = expanduser("~/.azure/credentials")
        try:
            config = configparser.ConfigParser()
            config.read(path)
        except Exception as exc:
            self.fail("Failed to access {0}. Check that the file exists and you have read "
                      "access. {1}".format(path, str(exc)))
        credentials = dict()
        for key in AZURE_CREDENTIAL_ENV_MAPPING:
            try:
                credentials[key] = config.get(profile, key, raw=True)
            except Exception:
                pass

        if credentials.get('subscription_id') is None and not self.is_ad_resource:
            return None

        if subscription_id is not None:
            credentials['subscription_id'] = subscription_id

        return credentials

    def _get_msi_credentials(self, subscription_id=None, client_id=None, _cloud_environment=None, **kwargs):
        # Get object `cloud_environment` from string `_cloud_environment`
        cloud_environment = None
        if not _cloud_environment:
            cloud_environment = azure_cloud.AZURE_PUBLIC_CLOUD
        else:
            # try to look up "well-known" values via the name attribute on azure_cloud members
            all_clouds = [x[1] for x in inspect.getmembers(azure_cloud) if isinstance(x[1], azure_cloud.Cloud)]
            matched_clouds = [x for x in all_clouds if x.name == _cloud_environment]
            if len(matched_clouds) == 1:
                cloud_environment = matched_clouds[0]
            elif len(matched_clouds) > 1:
                self.fail("Azure SDK failure: more than one cloud matched for cloud_environment name '{0}'".format(_cloud_environment))
            else:
                if not urlparse.urlparse(_cloud_environment).scheme:
                    self.fail("cloud_environment must be an endpoint discovery URL or one of {0}".format([x.name for x in all_clouds]))
                try:
                    cloud_environment = self._get_cloud_from_metadata_endpoint(_cloud_environment)
                except Exception as exc:
                    self.fail("cloud_environment {0} could not be resolved: {1}".format(_cloud_environment, str(exc)), exception=traceback.format_exc())

        client_id = client_id or self._get_env('client_id')
        credential = managed_identity.ManagedIdentityCredential(client_id=client_id, cloud_environment=cloud_environment)
        subscription_id = subscription_id or self._get_env('subscription_id')
        if not subscription_id:
            try:
                # use the first subscription of the MSI
                subscription_client = SubscriptionClient(credential)
                subscription = next(subscription_client.subscriptions.list())
                subscription_id = str(subscription.subscription_id)
            except Exception as exc:
                self.fail("Failed to get MSI token: {0}. "
                          "Please check whether your machine enabled MSI or grant access to any subscription.".format(str(exc)))
        return {
            'credentials': credential,
            'subscription_id': subscription_id,
            'cloud_environment': cloud_environment,
            'auth_source': 'msi'
        }

    def _get_azure_cli_credentials(self, subscription_id=None):
        subscription_id = subscription_id or self._get_env('subscription_id')
        if not subscription_id:
            try:
                cmd = ["az", "account", "show", "--query", "id", "-o", "json"]
                subscription_id = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout.strip().strip('"')  # allow subprocess
            except Exception as ec:
                raise CLIError("Obtain the az login's subscription occurred exception as {0}".format(ec))

        try:
            cmd = ["az", "cloud", "show", "--query", "name", "-o", "json"]
            cloud_name = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout.strip().strip('"')  # allow subprocess
            all_clouds = [x[1] for x in inspect.getmembers(azure_cloud) if isinstance(x[1], azure_cloud.Cloud)]
            matched_clouds = [x for x in all_clouds if x.name == cloud_name]
        except Exception as ec:
            raise CLIError("Obtain the az login's active cloud occurred exception as {0}".format(ec))

        if len(matched_clouds) != 1:
            raise CLIError("Obtain the active cloud failed, There is no or multiple matching clouds")

        cli_credentials = {
            'credentials': AzureCliCredential(),
            'subscription_id': subscription_id,
            'cloud_environment': matched_clouds[0],
        }
        return cli_credentials

    def _get_env_credentials(self, subscription_id=None):
        env_credentials = dict()
        for attribute in AZURE_CREDENTIAL_ENV_MAPPING:
            env_credentials[attribute] = self._get_env(attribute)

        if env_credentials['profile']:
            credentials = self._get_profile(env_credentials['profile'], subscription_id=subscription_id)
            return credentials

        # Env counts as usable auth only when client_id or ad_user is set; otherwise fall through to credential_file / az-cli.
        if not env_credentials.get('client_id') and not env_credentials.get('ad_user'):
            return None

        # Merge caller subscription_id so workload-identity flows succeed when AZURE_SUBSCRIPTION_ID is not injected.
        if subscription_id is not None:
            env_credentials['subscription_id'] = subscription_id

        if env_credentials.get('subscription_id') is None and not self.is_ad_resource:
            return None

        return env_credentials

    def _get_credentials(self, auth_source=None, **params):
        # Get authentication credentials.
        self.log('Getting credentials')

        arg_credentials = dict()
        for attribute, env_variable in AZURE_CREDENTIAL_ENV_MAPPING.items():
            arg_credentials[attribute] = params.get(attribute, None)

        if auth_source == 'msi':
            self.log('Retrieving credentials from MSI')
            return self._get_msi_credentials(subscription_id=params.get('subscription_id'), client_id=params.get('client_id'),
                                             _cloud_environment=params.get('cloud_environment'))

        if auth_source == 'cli':
            try:
                self.log('Retrieving credentials from Azure CLI profile')
                cli_credentials = self._get_azure_cli_credentials(subscription_id=params.get('subscription_id'))
                return cli_credentials
            except CLIError as err:
                self.fail("Azure CLI profile cannot be loaded - {0}".format(err))

        if auth_source == 'env':
            self.log('Retrieving credentials from environment')
            env_credentials = self._get_env_credentials(subscription_id=params.get('subscription_id'))
            return env_credentials

        if auth_source == 'credential_file':
            self.log("Retrieving credentials from credential file")
            profile = params.get('profile') or 'default'
            default_credentials = self._get_profile(profile, subscription_id=params.get('subscription_id'))
            return default_credentials

        # auto, precedence: module parameters -> environment variables -> default profile in ~/.azure/credentials -> azure cli
        # try module params
        if arg_credentials['profile'] is not None:
            self.log('Retrieving credentials with profile parameter.')
            credentials = self._get_profile(arg_credentials['profile'], subscription_id=params.get('subscription_id'))
            return credentials

        if arg_credentials['client_id'] or arg_credentials['ad_user']:
            self.log('Received credentials from parameters.')
            return arg_credentials

        # try environment
        env_credentials = self._get_env_credentials(subscription_id=params.get('subscription_id'))
        if env_credentials:
            self.log('Received credentials from env.')
            return env_credentials

        # try default profile from ~./azure/credentials
        default_credentials = self._get_profile(subscription_id=params.get('subscription_id'))
        if default_credentials:
            self.log('Retrieved default profile credentials from ~/.azure/credentials.')
            return default_credentials

        try:
            self.log('Retrieving credentials from AzureCLI profile')
            cli_credentials = self._get_azure_cli_credentials(subscription_id=params.get('subscription_id'))
            return cli_credentials
        except CLIError as ce:
            self.log('Error getting AzureCLI profile credentials - {0}'.format(ce))

        return None

    def _get_cloud_from_metadata_endpoint(self, metadata_endpoint):
        _knownClouds = azure_cloud.KNOWN_CLOUDS
        return next(cloud for cloud in _knownClouds if cloud.endpoints.resource_manager.lower().rstrip('/') == metadata_endpoint.lower().rstrip('/'))

    def log(self, msg, pretty_print=False):
        pass
        # Use only during module development
        # if self.debug:
        #     log_file = open('azure_rm.log', 'a')
        #     if pretty_print:
        #         log_file.write(json.dumps(msg, indent=4, sort_keys=True))
        #     else:
        #         log_file.write(msg + u'\n')
