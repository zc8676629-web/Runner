"""通过离线计划与组合展开验证执行禁令，不建立浏览器或真实业务连接。"""

import copy

import pytest

from runner_core.execution_policy import (
    ExecutionPolicyError,
    normalize_execution_policy,
    validate_execution_policy,
)

POLICY = {"version": 1, "forbidden_effects": ["real_messaging", "financial", "billable"]}


def leaf(**changes):
    step = {
        "id": "purchase-view",
        "action_ref": "neutral.purchase.inspect",
        "op": "click",
        "effects": {
            "kind": "page_interaction",
            "execution_risks": {effect: "none" for effect in POLICY["forbidden_effects"]},
        },
    }
    step.update(changes)
    return step


def plan(step=None):
    return {"execution_policy": copy.deepcopy(POLICY), "steps": [leaf() if step is None else step]}


def test_absent_policy_preserves_legacy_missing_risks_and_unknown_operation():
    validate_execution_policy({"steps": [{"id": "legacy", "op": "arbitrary"}]})
    validate_execution_policy({"execution_policy": None})


def test_normalization_copies_only_constraints_without_mutating_input():
    raw = copy.deepcopy(POLICY)
    result = normalize_execution_policy(raw)
    result["forbidden_effects"].append("example")
    assert raw == POLICY
    assert normalize_execution_policy(None) is None


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"version": True, "forbidden_effects": ["financial"]},
        {"version": 2, "forbidden_effects": ["financial"]},
        {"version": 1, "forbidden_effects": []},
        {"version": 1, "forbidden_effects": "financial"},
        {"version": 1, "forbidden_effects": ["other"]},
        {"version": 1, "forbidden_effects": ["financial", "financial"]},
        {"version": 1, "forbidden_effects": [False]},
        {**POLICY, "override": True},
        {**POLICY, "allow_unknown": True},
        {**POLICY, "authorization": "old-session"},
    ],
)
def test_invalid_policies_cannot_disable_or_override_boundary(raw):
    with pytest.raises(ExecutionPolicyError):
        normalize_execution_policy(raw)


def test_explicit_none_allows_purchase_read_only_click_without_name_heuristic():
    actual = plan(leaf(business_name="采购付款结算只读表格"))
    previous = copy.deepcopy(actual)
    validate_execution_policy(actual)
    assert actual == previous


def test_hover_still_requires_explicit_safe_effects():
    validate_execution_policy(plan(leaf(op="hover")))
    step = leaf(op="hover")
    step["effects"]["execution_risks"]["real_messaging"] = "unresolved"
    with pytest.raises(ExecutionPolicyError):
        validate_execution_policy(plan(step))


@pytest.mark.parametrize("effect", POLICY["forbidden_effects"])
@pytest.mark.parametrize("risk", ["present", "unresolved"])
def test_forbidden_and_unknown_risks_block_before_dispatch(effect, risk):
    step = leaf()
    step["effects"]["execution_risks"][effect] = risk
    with pytest.raises(ExecutionPolicyError) as caught:
        validate_execution_policy(plan(step))
    error = caught.value
    assert error.effect == effect
    assert error.status == risk
    assert error.step_id == "purchase-view"
    assert error.action_id == "neutral.purchase.inspect"
    assert error.dispatched is False


@pytest.mark.parametrize(
    "effects",
    [None, {}, {"kind": "read"}, {"execution_risks": {}}, {"execution_risks": []}],
)
def test_read_name_and_click_do_not_make_missing_risk_safe(effects):
    with pytest.raises(ExecutionPolicyError):
        validate_execution_policy(plan(leaf(op="wait", effects=effects)))


@pytest.mark.parametrize("risk", [False, True, 0, None, "safe", {"override": "none"}])
def test_malformed_risk_state_is_not_permission(risk):
    step = leaf()
    step["effects"]["execution_risks"]["financial"] = risk
    with pytest.raises(ExecutionPolicyError, match="invalid_risk_declaration"):
        validate_execution_policy(plan(step))


def test_only_declared_forbidden_effects_are_constrained():
    actual = plan(leaf(effects={"execution_risks": {"financial": "none"}}))
    actual["execution_policy"]["forbidden_effects"] = ["financial"]
    validate_execution_policy(actual)


def test_leaf_present_cannot_inherit_safe_composite_shell():
    # 与编译器的展开结果同形：组的none仅作组合元数据，真实风险来自每个叶子。
    harmless = leaf(id="preview")
    dangerous = leaf(id="submit", action_ref="neutral.send")
    dangerous["effects"]["execution_risks"]["real_messaging"] = "present"
    actual = {
        "execution_policy": POLICY,
        "action_groups": [{"id": "safe-shell", "effects": harmless["effects"]}],
        "steps": [harmless, dangerous],
    }
    with pytest.raises(ExecutionPolicyError) as caught:
        validate_execution_policy(actual)
    assert caught.value.step_id == "submit"
    assert caught.value.effect == "real_messaging"


def test_unexpanded_composite_is_rejected_even_with_none_shell():
    with pytest.raises(ExecutionPolicyError, match="unexpanded_composite"):
        validate_execution_policy(plan(leaf(kind="composite", members=[leaf()])))


@pytest.mark.parametrize("steps", [None, [], {}, [None]])
def test_explicit_policy_requires_expanded_leaf_list(steps):
    with pytest.raises(ExecutionPolicyError):
        validate_execution_policy({"execution_policy": POLICY, "steps": steps})


def test_real_composition_expansion_retains_each_leaf_risk():
    from runner_core.action_composition import expand_calls

    safe = leaf()["effects"]
    unsafe = copy.deepcopy(safe)
    unsafe["execution_risks"]["financial"] = "present"
    registry = {
        "actions": {
            "neutral.route": {
                "kind": "composite",
                "version": "fixture-v1",
                "effects": safe,
                "parameter_schema": {"test": {"type": "object", "properties": {}}},
                "members": {
                    "test": [
                        {"id": "preview", "action": "neutral.preview"},
                        {"id": "pay", "action": "neutral.pay"},
                    ]
                },
            },
            "neutral.preview": {"variants": {"test": {"op": "click", "effects": safe}}},
            "neutral.pay": {"variants": {"test": {"op": "click", "effects": unsafe}}},
        }
    }
    calls, groups, _ = expand_calls(
        [{"id": "route", "action": "neutral.route", "source": "offline-test"}],
        registry,
        {"platform": "test"},
    )
    steps = [
        {
            **copy.deepcopy(registry["actions"][call["action"]]["variants"]["test"]),
            "id": call["id"],
            "action_ref": call["action"],
        }
        for call in calls
    ]
    assert [step["id"] for step in steps] == ["route.preview", "route.pay"]
    with pytest.raises(ExecutionPolicyError) as caught:
        validate_execution_policy(
            {"execution_policy": POLICY, "steps": steps, "action_groups": groups}
        )
    assert caught.value.step_id == "route.pay"
    assert caught.value.effect == "financial"


def test_public_hover_plan_requires_fresh_postcondition():
    from types import SimpleNamespace
    from unittest.mock import Mock, patch

    from runner_core.validation import validate

    route = {'environment': 'https://example.test', 'start_url': 'https://example.test/page',
             'inputs': {}, 'poll_ms': 200,
             'steps': [{'id': 'tip', 'op': 'hover', 'after': 'dom_checked',
                        'target': {'scope': 'main', 'selector': 'button'},
                        'expect': [{'scope': 'document', 'selector': '[role=tooltip]', 'count': 1}]}]}
    project = SimpleNamespace(adapter=SimpleNamespace(validate_plan=Mock()), accepts_url=lambda _: True)
    with patch('runner_core.projects.load_project', return_value=project):
        validate(route)
        route['steps'][0]['allow_preexisting'] = True
        with pytest.raises(ValueError, match='HOVER_REQUIRES_FRESH_POSTCONDITION'):
            validate(route)


def test_public_drag_requires_two_targets_and_safe_effects():
    from types import SimpleNamespace
    from unittest.mock import Mock, patch

    from runner_core.validation import validate

    route = {'environment': 'https://example.test', 'start_url': 'https://example.test/page',
             'inputs': {}, 'poll_ms': 200,
             'steps': [{'id': 'sort', 'op': 'drag', 'after': 'dom_checked',
                        'target': {'scope': 'main', 'selector': '.source'},
                        'drag_target': {'scope': 'main', 'selector': '.destination'},
                        'expect': [{'scope': 'main', 'selector': '.sorted', 'count': 1}]}]}
    project = SimpleNamespace(adapter=SimpleNamespace(validate_plan=Mock()), accepts_url=lambda _: True)
    with patch('runner_core.projects.load_project', return_value=project):
        validate(route)
        destination = route['steps'][0].pop('drag_target')
        with pytest.raises(ValueError, match='DRAG_REQUIRES_TWO_TARGETS'):
            validate(route)
        route['steps'][0]['drag_target'] = destination
        route['steps'][0]['allow_preexisting'] = True
        with pytest.raises(ValueError, match='DRAG_REQUIRES_FRESH_POSTCONDITION'):
            validate(route)
    step = leaf(op='drag')
    step['effects']['execution_risks']['financial'] = 'unresolved'
    with pytest.raises(ExecutionPolicyError):
        validate_execution_policy(plan(step))
