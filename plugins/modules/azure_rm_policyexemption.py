#!/usr/bin/python
#
# Copyright (c) 2026 Bill Peck (@p3ck)
#
# GNU General Public License v3.0+ (see COPYING or https://www.gnu.org/licenses/gpl-3.0.txt)

from __future__ import absolute_import, division, print_function
__metaclass__ = type

DOCUMENTATION = '''
---
module: azure_rm_policyexemption
version_added: "4.4.0"
short_description: Manage an Azure policy exemption
description:
    - Create, update, or delete a policy exemption at the subscription, resource group, or an explicit scope.
    - Fields the task does not set are carried over from the existing exemption, except I(display_name),
      which defaults to the exemption name. The fields this module does not manage (resource selectors,
      assignment scope validation) are preserved on update.
options:
    name:
        description: Name of the policy exemption.
        required: true
        type: str
    policy_assignment_id:
        description:
            - The resource ID of the policy assignment the exemption exempts resources from.
            - Required when I(state=present).
        type: str
    exemption_category:
        description:
            - The exemption category.
            - Required when I(state=present).
        type: str
        choices: [Waiver, Mitigated]
    expires_on:
        description:
            - The expiration date of the exemption, for example C(2027-12-31).
            - Omit to keep the stored expiration date; an empty string clears it.
            - An exemption without an expiration date never expires.
        type: str
    display_name:
        description:
            - Display name of the policy exemption.
            - Defaults to the exemption name when omitted.
        type: str
    description:
        description: Description of the policy exemption. Omit to keep the stored description.
        type: str
    policy_definition_reference_ids:
        description:
            - The policy definition reference IDs within the initiative (policy set definition) the
              exemption applies to, when the assigned policy is an initiative.
            - An empty list clears the reference IDs, restricting the exemption to the whole initiative;
              omitting them carries the stored IDs over.
        type: list
        elements: str
    metadata:
        description:
            - Additional metadata for the policy exemption.
            - An empty dict clears the metadata; omitting it carries the stored metadata over.
        type: dict
    resource_group:
        description:
            - Manage the exemption at the resource group scope.
            - Mutually exclusive with I(scope); when both are omitted the exemption is created at the subscription scope.
        type: str
    scope:
        description:
            - The full scope ID to manage the exemption at, for example a management group or an individual resource.
            - Mutually exclusive with I(resource_group); when both are omitted the exemption is created at the subscription scope.
        type: str
    state:
        description: Desired state of the policy exemption.
        type: str
        choices: [present, absent]
        default: present
extends_documentation_fragment:
    - azure.azcollection.azure
author:
    - Bill Peck (@p3ck)
'''

EXAMPLES = '''
- name: Exempt a resource group from a policy assignment until a date
  azure.azcollection.azure_rm_policyexemption:
    name: exempt-analytics
    resource_group: analytics
    policy_assignment_id: /subscriptions/{{ subscription_id }}/providers/Microsoft.Authorization/policyAssignments/audit-vm-tags
    exemption_category: Mitigated
    expires_on: 2027-12-31
    display_name: Exempt analytics until migration
    description: The analytics resource group is being migrated and is exempt until it lands

- name: Waive a policy permanently for a specific resource
  azure.azcollection.azure_rm_policyexemption:
    name: waive-special-vm
    scope: /subscriptions/{{ subscription_id }}/resourceGroups/analytics/providers/Microsoft.Compute/virtualMachines/special
    policy_assignment_id: /subscriptions/{{ subscription_id }}/providers/Microsoft.Authorization/policyAssignments/audit-vm-tags
    exemption_category: Waiver

- name: Remove a policy exemption
  azure.azcollection.azure_rm_policyexemption:
    name: exempt-analytics
    state: absent
'''

RETURN = '''
policy_exemption:
    description: The policy exemption.
    returned: when I(state=present)
    type: dict
    sample: {"name": "exempt-analytics", "display_name": "Exempt analytics until migration",
             "exemption_category": "Mitigated", "expires_on": "2027-12-31T00:00:00Z"}
'''

try:
    from azure.core.exceptions import ResourceNotFoundError
    from azure.mgmt.resource.policy import models
except ImportError:
    pass

from ansible_collections.azure.azcollection.plugins.module_utils.azure_rm_common import AzureRMModuleBase

from datetime import datetime, timezone


class AzureRMPolicyExemption(AzureRMModuleBase):
    def __init__(self):
        self.module_arg_spec = dict(
            name=dict(type='str', required=True),
            policy_assignment_id=dict(type='str'),
            exemption_category=dict(type='str', choices=['Waiver', 'Mitigated']),
            expires_on=dict(type='str'),
            display_name=dict(type='str'),
            description=dict(type='str'),
            policy_definition_reference_ids=dict(type='list', elements='str'),
            metadata=dict(type='dict'),
            resource_group=dict(type='str'),
            scope=dict(type='str'),
            state=dict(type='str', choices=['present', 'absent'], default='present'),
        )

        self.name = None
        self.policy_assignment_id = None
        self.exemption_category = None
        self.expires_on = None
        self.display_name = None
        self.description = None
        self.policy_definition_reference_ids = None
        self.metadata = None
        self.resource_group = None
        self.scope = None
        self.state = None

        self.results = dict(changed=False)

        super(AzureRMPolicyExemption, self).__init__(
            derived_arg_spec=self.module_arg_spec, supports_check_mode=True, supports_tags=False,
            mutually_exclusive=[('resource_group', 'scope')],
            required_if=[('state', 'present', ('policy_assignment_id', 'exemption_category'))])

    def exec_module(self, **kwargs):
        for key in list(self.module_arg_spec.keys()):
            setattr(self, key, kwargs[key])

        scope = self._scope()
        existing = self.get_policy_exemption(scope)

        if self.state == 'absent':
            if existing is not None:
                self.results['changed'] = True
                if not self.check_mode:
                    self.delete_policy_exemption(scope)
            return self.results

        desired = self._policy_exemption(existing)
        self.results['changed'] = existing is None or self._comparable(existing) != self._comparable(desired)

        if not self.results['changed']:
            self.results['policy_exemption'] = self._format(existing)
            return self.results
        if self.check_mode:
            self.results['policy_exemption'] = self._format(desired)
            return self.results

        try:
            exemption = self.policy_client.policy_exemptions.create_or_update(
                scope=scope, policy_exemption_name=self.name, parameters=desired)
        except Exception as exc:
            self.fail('Error creating / updating policy exemption {0}: {1}'.format(self.name, str(exc)))

        self.results['policy_exemption'] = self._format(exemption)
        return self.results

    def _scope(self):
        if self.scope:
            return self.scope
        if self.resource_group:
            return '/subscriptions/{0}/resourceGroups/{1}'.format(self.subscription_id, self.resource_group)
        return '/subscriptions/{0}'.format(self.subscription_id)

    def get_policy_exemption(self, scope):
        self.log('Get policy exemption {0}'.format(self.name))
        try:
            return self.policy_client.policy_exemptions.get(scope=scope, policy_exemption_name=self.name)
        except ResourceNotFoundError:
            return None
        except Exception as exc:
            self.fail('Error retrieving policy exemption {0}: {1}'.format(self.name, str(exc)))

    def delete_policy_exemption(self, scope):
        self.log('Delete policy exemption {0}'.format(self.name))
        try:
            self.policy_client.policy_exemptions.delete(scope=scope, policy_exemption_name=self.name)
        except Exception as exc:
            self.fail('Error deleting policy exemption {0}: {1}'.format(self.name, str(exc)))

    def _policy_exemption(self, existing):
        """Build the exemption payload.

        The task is authoritative for the fields it sets; every field it
        omits and every field this module does not manage (resource
        selectors, assignment scope validation) is carried forward from
        the existing exemption so the full-replace update does not reset
        it.
        """
        resource = models.PolicyExemption(
            policy_assignment_id=self.policy_assignment_id,
            exemption_category=self.exemption_category,
            expires_on=self._expires_on(existing),
            display_name=self.display_name or self.name,
            description=self.description if self.description is not None
            else (existing.description if existing is not None else None),
            # An empty list clears the reference IDs; None carries them over.
            policy_definition_reference_ids=self.policy_definition_reference_ids
            if self.policy_definition_reference_ids is not None
            else (existing.policy_definition_reference_ids if existing is not None else None),
            # An empty dict clears the metadata; None carries it over.
            metadata=self.metadata if self.metadata is not None
            else (existing.metadata if existing is not None else None),
        )
        if existing is not None:
            resource.resource_selectors = existing.resource_selectors
            resource.assignment_scope_validation = existing.assignment_scope_validation
        return resource

    def _expires_on(self, existing):
        """Resolve the desired expiration date.

        An omitted value keeps the stored date, an empty string clears it,
        and any other value is parsed as a date.
        """
        if self.expires_on is None:
            return existing.expires_on if existing is not None else None
        if self.expires_on == '':
            return None
        return self._parse_expires_on()

    def _parse_expires_on(self):
        """Parse the task's expiration date into an aware UTC datetime."""
        try:
            parsed = datetime.fromisoformat(self.expires_on.replace('Z', '+00:00'))
        except ValueError:
            try:
                parsed = datetime.strptime(self.expires_on, '%Y-%m-%d')
            except ValueError:
                self.fail("expires_on must be a date in YYYY-MM-DD or full ISO format, "
                          "for example 2027-12-31 or 2027-12-31T23:59:59Z, got '{0}'".format(self.expires_on))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed

    @staticmethod
    def _utc(value):
        return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value

    def _comparable(self, exemption):
        return dict(
            policy_assignment_id=exemption.policy_assignment_id,
            exemption_category=exemption.exemption_category,
            expires_on=self._utc(exemption.expires_on),
            display_name=exemption.display_name,
            description=exemption.description or None,
            policy_definition_reference_ids=exemption.policy_definition_reference_ids or [],
            metadata=exemption.metadata or {},
        )

    def _format(self, exemption):
        return exemption.as_dict()


def main():
    AzureRMPolicyExemption()


if __name__ == '__main__':
    main()
