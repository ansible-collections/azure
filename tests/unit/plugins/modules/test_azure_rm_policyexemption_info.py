from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from azure.core.exceptions import ResourceNotFoundError
from azure.mgmt.resource.policy import models

from ansible_collections.azure.azcollection.plugins.modules.azure_rm_policyexemption_info import AzureRMPolicyExemptionInfo


def module(not_found=False):
    obj = AzureRMPolicyExemptionInfo.__new__(AzureRMPolicyExemptionInfo)
    obj.module_arg_spec = dict.fromkeys(('name', 'resource_group', 'scope'))
    obj.results = dict(changed=False, policy_exemptions=[])
    obj.azure_auth = SimpleNamespace(subscription_id='sub')
    client = MagicMock()
    # The model constructor ignores readonly attributes such as id, so they
    # are assigned after construction like the SDK deserializer does.

    def exemption():
        exemption = models.PolicyExemption(
            policy_assignment_id='/subscriptions/sub/providers/Microsoft.Authorization/policyAssignments/audit-vm-tags',
            exemption_category='Waiver', display_name='Exempt analytics')
        exemption.id = '/subscriptions/sub/providers/Microsoft.Authorization/policyExemptions/exempt-analytics'
        exemption.name = 'exempt-analytics'
        return exemption

    if not_found:
        client.policy_exemptions.get.side_effect = ResourceNotFoundError('missing')
    else:
        client.policy_exemptions.get.return_value = exemption()
        client.policy_exemptions.list.return_value = [exemption()]
        client.policy_exemptions.list_for_resource_group.return_value = [exemption()]
        client.policy_exemptions.list_for_management_group.return_value = [exemption()]
    obj._policy_client = client
    obj.name = None
    obj.resource_group = None
    obj.scope = None
    obj.module = SimpleNamespace(debug=MagicMock())

    def fail(message):
        raise ValueError(message)
    obj.fail = MagicMock(side_effect=fail)
    return obj, client


def test_policy_exemption_info_get():
    obj, client = module()
    result = obj.exec_module(name='exempt-analytics', resource_group=None, scope=None)
    client.policy_exemptions.get.assert_called_once_with(
        scope='/subscriptions/sub', policy_exemption_name='exempt-analytics')
    assert len(result['policy_exemptions']) == 1
    assert result['policy_exemptions'][0]['name'] == 'exempt-analytics'


def test_policy_exemption_info_missing_name_is_empty():
    obj, client = module(not_found=True)
    result = obj.exec_module(name='missing', resource_group=None, scope=None)
    assert result['policy_exemptions'] == []


def test_policy_exemption_info_list():
    obj, client = module()
    result = obj.exec_module(name=None, resource_group=None, scope=None)
    client.policy_exemptions.list.assert_called_once_with(filter='atScope()')
    assert len(result['policy_exemptions']) == 1


def test_policy_exemption_info_list_for_resource_group():
    obj, client = module()
    result = obj.exec_module(name=None, resource_group='analytics', scope=None)
    client.policy_exemptions.list_for_resource_group.assert_called_once_with(
        resource_group_name='analytics', filter='atScope()')
    client.policy_exemptions.list.assert_not_called()
    assert len(result['policy_exemptions']) == 1


def test_policy_exemption_info_get_at_resource_group_scope():
    obj, client = module()
    result = obj.exec_module(name='exempt-analytics', resource_group='analytics', scope=None)
    client.policy_exemptions.get.assert_called_once_with(
        scope='/subscriptions/sub/resourceGroups/analytics', policy_exemption_name='exempt-analytics')
    assert len(result['policy_exemptions']) == 1


def test_policy_exemption_info_lists_for_management_group():
    obj, client = module()
    result = obj.exec_module(name=None, resource_group=None,
                             scope='/providers/Microsoft.Management/managementGroups/landing-zones')
    client.policy_exemptions.list_for_management_group.assert_called_once_with(
        management_group_id='landing-zones', filter='atScope()')
    client.policy_exemptions.list.assert_not_called()
    assert len(result['policy_exemptions']) == 1


def test_policy_exemption_info_parses_management_group_scope_leniently():
    obj, client = module()
    obj.exec_module(name=None, resource_group=None,
                    scope='/providers/microsoft.management/managementgroups/landing-zones/')
    client.policy_exemptions.list_for_management_group.assert_called_once_with(
        management_group_id='landing-zones', filter='atScope()')


def test_policy_exemption_info_scope_requires_name():
    obj, client = module()
    with pytest.raises(ValueError, match='name is required when scope is set'):
        obj.exec_module(name=None, resource_group=None, scope='/subscriptions/sub/resourceGroups/analytics')
