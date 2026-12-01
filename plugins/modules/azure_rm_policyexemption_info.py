#!/usr/bin/python
#
# Copyright (c) 2026 Bill Peck (@p3ck)
#
# GNU General Public License v3.0+ (see COPYING or https://www.gnu.org/licenses/gpl-3.0.txt)

from __future__ import absolute_import, division, print_function
__metaclass__ = type

DOCUMENTATION = '''
---
module: azure_rm_policyexemption_info
version_added: "4.4.0"
short_description: Get Azure policy exemption facts
description:
    - Get one policy exemption or list policy exemptions at the subscription, resource group, or an explicit scope.
options:
    name:
        description: Return only this policy exemption. When omitted, list exemptions.
        type: str
    resource_group:
        description:
            - List exemptions at the resource group scope.
            - Mutually exclusive with I(scope); when both are omitted exemptions are listed at the subscription scope.
        type: str
    scope:
        description:
            - The full scope ID to query exemptions at.
            - Management group scopes can be listed without I(name); every other scope requires I(name).
        type: str
extends_documentation_fragment:
    - azure.azcollection.azure
author:
    - Bill Peck (@p3ck)
'''

EXAMPLES = '''
- name: Get a policy exemption
  azure.azcollection.azure_rm_policyexemption_info:
    name: exempt-analytics

- name: List policy exemptions in the subscription
  azure.azcollection.azure_rm_policyexemption_info:

- name: List policy exemptions at a resource group scope
  azure.azcollection.azure_rm_policyexemption_info:
    resource_group: analytics
'''

RETURN = '''
policy_exemptions:
    description: List of policy exemptions.
    returned: always
    type: list
    elements: dict
    sample: [{"name": "exempt-analytics", "display_name": "Exempt analytics until migration",
              "exemption_category": "Mitigated", "expires_on": "2027-12-31T00:00:00Z",
              "policy_assignment_id": "/subscriptions/sub/providers/Microsoft.Authorization/policyAssignments/audit-vm-tags"}]
'''

try:
    from azure.core.exceptions import ResourceNotFoundError
except ImportError:
    pass

from ansible_collections.azure.azcollection.plugins.module_utils.azure_rm_common import AzureRMModuleBase


class AzureRMPolicyExemptionInfo(AzureRMModuleBase):
    def __init__(self):
        self.module_arg_spec = dict(
            name=dict(type='str'),
            resource_group=dict(type='str'),
            scope=dict(type='str'),
        )
        self.results = dict(changed=False, policy_exemptions=[])
        super(AzureRMPolicyExemptionInfo, self).__init__(
            derived_arg_spec=self.module_arg_spec, supports_check_mode=True,
            supports_tags=False, facts_module=True,
            mutually_exclusive=[('resource_group', 'scope')])

    def exec_module(self, **kwargs):
        for key in list(self.module_arg_spec.keys()):
            setattr(self, key, kwargs[key])

        scope = self._scope()
        if self.name:
            try:
                exemptions = [self.policy_client.policy_exemptions.get(
                    scope=scope, policy_exemption_name=self.name)]
            except ResourceNotFoundError:
                exemptions = []
            except Exception as exc:
                self.fail('Error retrieving policy exemption {0}: {1}'.format(self.name, str(exc)))
        elif self.resource_group:
            try:
                exemptions = list(self.policy_client.policy_exemptions.list_for_resource_group(
                    resource_group_name=self.resource_group, filter='atScope()'))
            except Exception as exc:
                self.fail('Error listing policy exemptions in resource group {0}: {1}'.format(
                    self.resource_group, str(exc)))
        elif self.scope:
            scope = self.scope.rstrip('/')
            if scope.lower().startswith('/providers/microsoft.management/managementgroups/'):
                try:
                    exemptions = list(self.policy_client.policy_exemptions.list_for_management_group(
                        management_group_id=scope.rsplit('/', 1)[1], filter='atScope()'))
                except Exception as exc:
                    self.fail('Error listing policy exemptions for management group {0}: {1}'.format(
                        self.scope, str(exc)))
            else:
                self.fail('name is required when scope is set, unless the scope is a management group')
        else:
            try:
                exemptions = list(self.policy_client.policy_exemptions.list(filter='atScope()'))
            except Exception as exc:
                self.fail('Error listing policy exemptions: {0}'.format(str(exc)))
        self.results['policy_exemptions'] = [self._format(exemption) for exemption in exemptions]
        return self.results

    def _scope(self):
        if self.scope:
            return self.scope
        if self.resource_group:
            return '/subscriptions/{0}/resourceGroups/{1}'.format(self.subscription_id, self.resource_group)
        return '/subscriptions/{0}'.format(self.subscription_id)

    def _format(self, exemption):
        return exemption.as_dict()


def main():
    AzureRMPolicyExemptionInfo()


if __name__ == '__main__':
    main()
