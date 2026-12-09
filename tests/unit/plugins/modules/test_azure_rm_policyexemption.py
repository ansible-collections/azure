from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from azure.core.exceptions import ResourceNotFoundError
from azure.mgmt.resource.policy import models

from ansible_collections.azure.azcollection.plugins.modules.azure_rm_policyexemption import AzureRMPolicyExemption


def module(existing=None, check_mode=False):
    obj = AzureRMPolicyExemption.__new__(AzureRMPolicyExemption)
    obj.module_arg_spec = dict.fromkeys(('name', 'policy_assignment_id', 'exemption_category', 'expires_on',
                                         'display_name', 'description', 'policy_definition_reference_ids',
                                         'metadata', 'resource_group', 'scope', 'state'))
    obj.results = dict(changed=False)
    obj.azure_auth = SimpleNamespace(subscription_id='sub')
    client = MagicMock()
    if existing is None:
        client.policy_exemptions.get.side_effect = ResourceNotFoundError('missing')
    else:
        client.policy_exemptions.get.return_value = existing
    obj._policy_client = client
    obj.module = SimpleNamespace(debug=MagicMock())
    obj.check_mode = check_mode

    def fail(message):
        raise ValueError(message)
    obj.fail = MagicMock(side_effect=fail)
    return obj, client


def params(**overrides):
    values = dict(name='exempt-analytics',
                  policy_assignment_id='/subscriptions/sub/providers/Microsoft.Authorization/policyAssignments/audit-vm-tags',
                  exemption_category='Mitigated', expires_on='2027-12-31',
                  display_name='Exempt analytics', description='The group is being migrated',
                  policy_definition_reference_ids=None, metadata=None,
                  resource_group=None, scope=None, state='present')
    values.update(overrides)
    return values


def existing_exemption():
    # The model constructor ignores readonly attributes such as id and scope,
    # so they are assigned after construction like the SDK deserializer does.
    exemption = models.PolicyExemption(
        policy_assignment_id=params()['policy_assignment_id'],
        exemption_category='Mitigated',
        expires_on=datetime(2027, 12, 31, tzinfo=timezone.utc),
        display_name='Exempt analytics', description='The group is being migrated')
    exemption.id = '/subscriptions/sub/providers/Microsoft.Authorization/policyExemptions/exempt-analytics'
    exemption.name = 'exempt-analytics'
    return exemption


def test_create_policy_exemption():
    obj, client = module()
    client.policy_exemptions.create_or_update.return_value = existing_exemption()
    result = obj.exec_module(**params())
    assert result['changed']
    body = client.policy_exemptions.create_or_update.call_args.kwargs['parameters']
    client.policy_exemptions.create_or_update.assert_called_once_with(
        scope='/subscriptions/sub', policy_exemption_name='exempt-analytics', parameters=body)
    assert body.exemption_category == 'Mitigated'
    assert body.expires_on == datetime(2027, 12, 31, tzinfo=timezone.utc)
    assert result['policy_exemption']['name'] == 'exempt-analytics'


def test_create_defaults_display_name_to_the_name():
    obj, client = module()
    client.policy_exemptions.create_or_update.return_value = existing_exemption()
    obj.exec_module(**params(display_name=None))
    assert client.policy_exemptions.create_or_update.call_args.kwargs['parameters'].display_name == 'exempt-analytics'


def test_create_check_mode():
    obj, client = module(check_mode=True)
    result = obj.exec_module(**params())
    assert result['changed']
    client.policy_exemptions.create_or_update.assert_not_called()


def test_existing_exemption_idempotency():
    obj, client = module(existing_exemption())
    assert not obj.exec_module(**params())['changed']
    client.policy_exemptions.create_or_update.assert_not_called()


def test_exemption_category_change():
    obj, client = module(existing_exemption())
    result = obj.exec_module(**params(exemption_category='Waiver'))
    assert result['changed']
    body = client.policy_exemptions.create_or_update.call_args.kwargs['parameters']
    assert body.exemption_category == 'Waiver'


def test_expiration_date_change():
    obj, client = module(existing_exemption())
    result = obj.exec_module(**params(expires_on='2028-06-30'))
    assert result['changed']
    body = client.policy_exemptions.create_or_update.call_args.kwargs['parameters']
    assert body.expires_on == datetime(2028, 6, 30, tzinfo=timezone.utc)


def test_expiration_date_matches_naive_service_datetime():
    # The service may return a naive datetime; it must compare equal to the
    # task's aware UTC datetime for the same instant.
    existing = existing_exemption()
    existing.expires_on = datetime(2027, 12, 31)
    obj, client = module(existing)
    assert not obj.exec_module(**params())['changed']
    client.policy_exemptions.create_or_update.assert_not_called()


def test_expiration_date_accepts_full_iso_format():
    obj, client = module()
    client.policy_exemptions.create_or_update.return_value = existing_exemption()
    obj.exec_module(**params(expires_on='2027-12-31T23:59:59Z'))
    body = client.policy_exemptions.create_or_update.call_args.kwargs['parameters']
    assert body.expires_on == datetime(2027, 12, 31, 23, 59, 59, tzinfo=timezone.utc)


def test_mitigated_exemption_without_expiration_is_allowed():
    obj, client = module()
    client.policy_exemptions.create_or_update.return_value = existing_exemption()
    result = obj.exec_module(**params(expires_on=None))
    assert result['changed']
    body = client.policy_exemptions.create_or_update.call_args.kwargs['parameters']
    assert body.expires_on is None


def test_invalid_expiration_date_is_rejected():
    obj, client = module()
    with pytest.raises(ValueError, match='expires_on must be a date'):
        obj.exec_module(**params(expires_on='not-a-date'))
    client.policy_exemptions.create_or_update.assert_not_called()


def test_empty_string_clears_the_expiration_date():
    obj, client = module(existing_exemption())
    result = obj.exec_module(**params(expires_on=''))
    assert result['changed']
    body = client.policy_exemptions.create_or_update.call_args.kwargs['parameters']
    assert body.expires_on is None


def test_empty_string_is_idempotent_once_cleared():
    existing = existing_exemption()
    existing.expires_on = None
    obj, client = module(existing)
    assert not obj.exec_module(**params(expires_on=''))['changed']
    client.policy_exemptions.create_or_update.assert_not_called()


def test_description_is_carried_forward_when_omitted():
    obj, client = module(existing_exemption())
    result = obj.exec_module(**params(description=None))
    assert not result['changed']
    client.policy_exemptions.create_or_update.assert_not_called()


def test_reference_ids_empty_list_clears_and_none_carries():
    existing = existing_exemption()
    existing.policy_definition_reference_ids = ['audit-tags']
    obj, client = module(existing)
    assert not obj.exec_module(**params())['changed']
    obj, client = module(existing)
    result = obj.exec_module(**params(policy_definition_reference_ids=[]))
    assert result['changed']
    assert client.policy_exemptions.create_or_update.call_args.kwargs['parameters'].policy_definition_reference_ids == []


def test_metadata_empty_dict_clears_and_none_carries():
    existing = existing_exemption()
    existing.metadata = {'ticket': 'OPS-123'}
    obj, client = module(existing)
    assert not obj.exec_module(**params())['changed']
    obj, client = module(existing)
    result = obj.exec_module(**params(metadata={}))
    assert result['changed']
    assert client.policy_exemptions.create_or_update.call_args.kwargs['parameters'].metadata == {}


def test_unmanaged_fields_are_carried_forward():
    existing = existing_exemption()
    existing.assignment_scope_validation = 'Default'
    obj, client = module(existing)
    obj.exec_module(**params(exemption_category='Waiver'))
    body = client.policy_exemptions.create_or_update.call_args.kwargs['parameters']
    assert body.assignment_scope_validation == 'Default'


def test_resource_group_scope():
    obj, client = module()
    client.policy_exemptions.create_or_update.return_value = existing_exemption()
    obj.exec_module(**params(resource_group='analytics'))
    assert client.policy_exemptions.create_or_update.call_args.kwargs['scope'] == \
        '/subscriptions/sub/resourceGroups/analytics'


def test_explicit_scope():
    obj, client = module()
    client.policy_exemptions.create_or_update.return_value = existing_exemption()
    scope = '/providers/Microsoft.Management/managementGroups/landing-zones'
    obj.exec_module(**params(scope=scope))
    assert client.policy_exemptions.create_or_update.call_args.kwargs['scope'] == scope


def test_delete_policy_exemption():
    obj, client = module(existing_exemption())
    assert obj.exec_module(**params(state='absent'))['changed']
    client.policy_exemptions.delete.assert_called_once_with(
        scope='/subscriptions/sub', policy_exemption_name='exempt-analytics')


def test_delete_check_mode():
    obj, client = module(existing_exemption(), check_mode=True)
    assert obj.exec_module(**params(state='absent'))['changed']
    client.policy_exemptions.delete.assert_not_called()


def test_delete_idempotency():
    obj, client = module()
    assert not obj.exec_module(**params(state='absent'))['changed']
    client.policy_exemptions.delete.assert_not_called()
