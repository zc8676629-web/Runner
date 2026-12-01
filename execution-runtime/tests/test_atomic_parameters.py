"""公共原子调用只接收注册表显式声明的业务参数，不能改身份或执行结构。"""
import copy

import pytest

from runner_core.action_composition import expand_calls
from runner_core.engine import Blocked


def registry():
    return {'actions': {'neutral.fill': {'kind': 'atomic', 'enabled': True,
             'variants': {'web': {'op': 'fill', 'target': {'selector': 'input'},
                                 'input': 'query', 'expect': [{'value': {'$input': 'query'}}]}},
             'parameter_schema': {'web': {'type': 'object', 'additionalProperties': False,
                                         'properties': {'query': {'type': 'string'}},
                                         'required': ['query']}}}}}


def test_two_atomic_calls_keep_distinct_parameters_and_base_inputs():
    original = registry()
    before = copy.deepcopy(original)
    inputs = {'platform': 'web', 'query': 'base'}
    calls = [{'id': 'first', 'action': 'neutral.fill', 'parameters': {'query': 'one'}},
             {'id': 'second', 'action': 'neutral.fill', 'parameters': {'query': 'two'}}]
    result, groups, _ = expand_calls(calls, original, inputs)
    assert [call['_input_overrides'] for call in result] == [{'query': 'one'}, {'query': 'two'}]
    assert all('parameters' not in call for call in result)
    assert groups == []
    assert inputs['query'] == 'base' and original == before
    assert calls[0]['parameters']['query'] == 'one'


@pytest.mark.parametrize('parameters', [{'query': 12}, {'target': {'selector': 'other'}},
                                      {'op': 'click'}, {'environment': 'https://evil.test'},
                                      {'platform': 'other'}, {'pms_project_id': '99'}, []])
def test_parameters_cannot_override_structure_identity_or_declared_type(parameters):
    with pytest.raises(Blocked):
        expand_calls([{'id': 'one', 'action': 'neutral.fill', 'parameters': parameters}],
                     registry(), {'platform': 'web', 'query': 'base'})


@pytest.mark.parametrize('name', ['platform', 'environment', 'pms_project_id', 'target',
                                 'target_id', 'custom_selector', '_private'])
def test_even_registry_schema_cannot_authorize_reserved_overrides(name):
    value = registry()
    value['actions']['neutral.fill']['parameter_schema']['web']['properties'][name] = {'type': 'string'}
    with pytest.raises(Blocked, match='PROTECTED_ATOMIC_PARAMETER'):
        expand_calls([{'id': 'one', 'action': 'neutral.fill'}], value,
                     {'platform': 'web', 'query': 'base'})


@pytest.mark.parametrize('field', ['effects', 'op', 'route_path', 'selector', 'record_key'])
def test_parameter_binding_cannot_change_protected_execution_fields(field):
    value = registry()
    variant = value['actions']['neutral.fill']['variants']['web']
    variant[field] = {'$input': 'query'}
    with pytest.raises(Blocked, match='PROTECTED_ATOMIC_PARAMETER_BINDING'):
        expand_calls([{'id': 'one', 'action': 'neutral.fill'}], value,
                     {'platform': 'web', 'query': 'base'})


def test_legacy_undeclared_action_and_internal_override_rules_are_unchanged():
    value = registry()
    del value['actions']['neutral.fill']['parameter_schema']
    expand_calls([{'id': 'one', 'action': 'neutral.fill'}], value, {'platform': 'web'})
    with pytest.raises(Blocked, match='ATOMIC_PARAMETERS_NOT_DECLARED'):
        expand_calls([{'id': 'one', 'action': 'neutral.fill', 'parameters': {'query': 'x'}}],
                     value, {'platform': 'web'})
    with pytest.raises(Blocked, match='INTERNAL_ACTION_FIELD_NOT_PUBLIC'):
        expand_calls([{'id': 'one', 'action': 'neutral.fill', '_input_overrides': {'query': 'x'}}],
                     value, {'platform': 'web'})


def test_old_schema_does_not_add_new_requirements_to_calls_without_parameters():
    expand_calls([{'id': 'one', 'action': 'neutral.fill'}], registry(), {'platform': 'web'})
    with pytest.raises(Blocked, match='DATA_GAP: ACTION_PARAMETER'):
        expand_calls([{'id': 'one', 'action': 'neutral.fill', 'parameters': {}}],
                     registry(), {'platform': 'web'})


def test_declared_but_unused_parameter_is_not_silently_accepted():
    value = registry()
    value['actions']['neutral.fill']['variants']['web'] = {'op': 'wait', 'expect': [{'count': 1}]}
    with pytest.raises(Blocked, match='UNUSED_ATOMIC_PARAMETER'):
        expand_calls([{'id': 'one', 'action': 'neutral.fill', 'parameters': {'query': 'x'}}],
                     value, {'platform': 'web'})


@pytest.mark.parametrize('query', ['', 'overlength'])
def test_explicit_string_length_constraints_are_honored(query):
    value = registry()
    value['actions']['neutral.fill']['parameter_schema']['web']['properties']['query'].update(
        minLength=1, maxLength=4)
    with pytest.raises(Blocked, match='ACTION_PARAMETER_LENGTH'):
        expand_calls([{'id': 'one', 'action': 'neutral.fill', 'parameters': {'query': query}}],
                     value, {'platform': 'web'})
