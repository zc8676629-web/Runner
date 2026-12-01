"""公共枚举参数与组合展开回归，不连接浏览器或改变产品目录。"""

import copy

import pytest

from runner_core.action_composition import check_value, expand_calls
from runner_core.engine import Blocked


@pytest.mark.parametrize(
    "value,schema",
    [
        ("日期", {"type": "string", "enum": ["文本", "日期"]}),
        (1, {"type": "number", "enum": [1.0, 2]}),
        (1.0, {"type": "number", "enum": [1]}),
        (True, {"type": "boolean", "enum": [True]}),
        ([1, {"ok": True}], {"type": "array", "enum": [[1.0, {"ok": True}]]}),
        ({"ok": False}, {"type": "object", "enum": [{"ok": False}]}),
    ],
)
def test_legal_json_values_remain_unmodified(value, schema):
    original = copy.deepcopy(value)
    check_value(value, schema, "kind")
    assert value == original


@pytest.mark.parametrize(
    "value,schema",
    [
        ("不存在", {"type": "string", "enum": ["文本", "日期"]}),
        (" 日期 ", {"type": "string", "enum": ["日期"]}),
        (2, {"type": "number", "enum": [1]}),
        (1, {"type": "number", "enum": [True]}),
        (False, {"type": "boolean", "enum": [0]}),
        ([True], {"type": "array", "enum": [[1]]}),
        ({"ok": True}, {"type": "object", "enum": [{"ok": 1}]}),
        ("文本", {"type": "string", "enum": []}),
        ("文本", {"type": "string", "enum": "文本"}),
        ("文本", {"type": "string", "enum": None}),
    ],
)
def test_illegal_enum_values_are_blocked_with_parameter_path(value, schema):
    with pytest.raises(Blocked, match="^ACTION_PARAMETER_ENUM: kind$"):
        check_value(value, schema, "kind")


def test_no_enum_and_old_type_finite_errors_remain_unchanged():
    check_value("任意字符串", {"type": "string"}, "kind")
    check_value(1.25, {"type": "number"}, "number")
    with pytest.raises(Blocked, match="ACTION_PARAMETER_TYPE: kind"):
        check_value(True, {"type": "number", "enum": [True]}, "kind")
    with pytest.raises(Blocked, match="ACTION_PARAMETER_NOT_FINITE: kind"):
        check_value(float("inf"), {"type": "number", "enum": [float("inf")]}, "kind")
    with pytest.raises(Blocked, match=r"ACTION_PARAMETER_ENUM: values\[0\]"):
        check_value(
            ["非法"], {"type": "array", "items": {"type": "string", "enum": ["合法"]}}, "values"
        )


def test_expansion_checks_explicit_and_inherited_parameters_before_emitting_leaves():
    registry = {
        "actions": {
            "generic.click": {"variants": {"web": {"op": "click"}}},
            "generic.flow": {
                "kind": "composite",
                "version": "fixture",
                "parameter_schema": {
                    "web": {
                        "properties": {"kind": {"type": "string", "enum": ["文本", "日期"]}},
                        "required": ["kind"],
                    }
                },
                "members": {"web": [{"id": "save", "action": "generic.click"}]},
            },
        }
    }
    call = {"id": "one", "action": "generic.flow", "source": "explicit test input"}
    for parameters, inputs in [({"kind": "日期"}, {}), ({}, {"kind": "文本"})]:
        leaves, _, _ = expand_calls(
            [{**call, "parameters": parameters}], registry, {"platform": "web", **inputs}
        )
        assert leaves[0]["_input_overrides"]["kind"] == (parameters or inputs)["kind"]
    for parameters, inputs in [({"kind": "非法"}, {}), ({}, {"kind": "非法"})]:
        with pytest.raises(Blocked, match="ACTION_PARAMETER_ENUM: kind"):
            expand_calls(
                [{**call, "parameters": parameters}], registry, {"platform": "web", **inputs}
            )
