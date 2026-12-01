"""把可复用业务组合展开成原子 Action，并检查参数、选择依据和检查点。

本模块只编译数据，不操作浏览器；输出交给 action_plans 固定版本。"""

import copy
import json
import math
import re

from .engine import Blocked

MAX_DEPTH = 8
MAX_STEPS = 256

# 公共每步参数只承接业务输入；页面身份、环境、执行策略与协议结构不可变更。
ATOMIC_PROTECTED_NAMES = {
    "platform",
    "environment",
    "start_url",
    "project_id",
    "record_id",
    "object_id",
    "target_id",
    "url",
    "origin",
    "identity",
    "target",
    "op",
    "effects",
    "guard",
    "after",
    "before",
    "expect",
    "scope",
    "selector",
    "authorization",
    "browser_policy",
    "entry_guard",
    "route_path",
    "expect_route_path",
    "input_overrides",
    "path",
    "record_key",
    "initial_identity",
    "page_binding",
    "input",
}


def atomic_parameter_schema(definition, platform):
    """从受信Action声明读取原子参数白名单，不把目录自动推导输入当作授权。"""
    declared = definition.get("parameter_schema")
    if declared is None:
        return None
    schema = declared.get(platform) if isinstance(declared, dict) else None
    if (
        not isinstance(schema, dict)
        or schema.get("type", "object") != "object"
        or schema.get("additionalProperties", False) is not False
        or not isinstance(schema.get("properties"), dict)
        or not isinstance(schema.get("required", []), list)
    ):
        raise Blocked("INVALID_ATOMIC_PARAMETER_SCHEMA")
    properties = schema["properties"]
    for name, field in properties.items():
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,99}", name)
            or name in ATOMIC_PROTECTED_NAMES
            or name.endswith(("_id", "_url", "_path", "_origin", "_platform", "_selector"))
            or not isinstance(field, dict)
            or field.get("type") not in {"string", "number", "boolean", "array", "object"}
        ):
            raise Blocked("PROTECTED_ATOMIC_PARAMETER")
    if any(
        not isinstance(name, str) or name not in properties for name in schema.get("required", [])
    ):
        raise Blocked("INVALID_ATOMIC_PARAMETER_SCHEMA")

    def check_structure(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if key in ATOMIC_PROTECTED_NAMES and key not in {
                    "target",
                    "expect",
                    "guard",
                    "before",
                    "after",
                }:
                    if input_references(child) & properties.keys():
                        raise Blocked("PROTECTED_ATOMIC_PARAMETER_BINDING")
                if (
                    key in {"target", "expect", "guard", "before", "after"}
                    and isinstance(child, dict)
                    and set(child) == {"$input"}
                ):
                    if input_references(child) & properties.keys():
                        raise Blocked("PROTECTED_ATOMIC_PARAMETER_BINDING")
                check_structure(child)
        elif isinstance(value, list):
            for child in value:
                check_structure(child)

    check_structure(definition.get("variants", {}).get(platform, {}))
    return schema


def input_references(value):
    """收集结构化值中的显式输入引用，供契约编译检查。"""
    if isinstance(value, dict):
        if set(value) == {"$input"}:
            return {value["$input"]}
        return set().union(*(input_references(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(input_references(v) for v in value))
    return set()


def variant_mirrors(definition):
    """从平台步骤生成应与 Action 目录同步的元数据。"""
    variants = definition["variants"]
    inputs = {}
    for platform, step in variants.items():
        names = input_references(step)
        if step.get("op") in {"fill", "key"} and isinstance(step.get("input"), str):
            names.add(step["input"])
        names.update(step.get("required_inputs", []))
        if step.get("selection_required"):
            names.add("selection")
        if step.get("after") == "inspected":
            names.add("assertions")
        inputs[platform] = sorted(names)
    return {
        "platforms": list(variants),
        "page_states": {p: v.get("region") for p, v in variants.items()},
        "guards": {p: v.get("guard") for p, v in variants.items()},
        "success_conditions": {p: v.get("after") for p, v in variants.items()},
        "timeout_ms": {p: v.get("timeout_ms") for p, v in variants.items()},
        "locator_scopes": {p: v.get("target", {}).get("scope") for p, v in variants.items()},
        "input_parameters": inputs,
    }


def synchronize_variant_metadata(registry):
    """将平台步骤的事实约束同步到目录镜像字段，避免两处定义漂移。"""
    for definition in registry["actions"].values():
        if definition.get("kind", "atomic") == "atomic":
            definition.update(variant_mirrors(definition))
    registry["variant_metadata_version"] = 1
    return registry


def validate_selection(rule):
    """检查选择规则的来源、类型和参数，保留反向用例明确要求的空选状态。"""
    if (
        not isinstance(rule, dict)
        or not isinstance(rule.get("source"), str)
        or not rule["source"].strip()
    ):
        raise Blocked("DATA_GAP: ACTION_SELECTION_RULE")
    kind = rule.get("kind")
    key = {"order": "order", "exact": "name", "semantic": "criteria"}.get(kind)
    if key is None or set(rule) - {"kind", "source", key, "fallback"}:
        raise Blocked("UNAPPROVED_ACTION_SELECTION")
    if "fallback" in rule and (kind != "semantic" or rule["fallback"] != "first_current_eligible"):
        raise Blocked("UNAPPROVED_ACTION_SELECTION_FALLBACK")
    if not isinstance(rule.get(key), str) or not rule[key].strip():
        raise Blocked("DATA_GAP: ACTION_SELECTION_RULE")
    if kind == "order" and rule[key] != "first":
        raise Blocked("UNAPPROVED_ACTION_SELECTION_ORDER")


def _enum_equal(left, right):
    """按JSON值比较枚举：数字1与1.0等价，但布尔值不能冒充数字（含容器内部）。"""
    if type(left) in (int, float) and type(right) in (int, float):
        return (
            (type(left) is int or math.isfinite(left))
            and (type(right) is int or math.isfinite(right))
            and left == right
        )
    if isinstance(left, str) and isinstance(right, str):
        return left == right
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_enum_equal(a, b) for a, b in zip(left, right))
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_enum_equal(left[k], right[k]) for k in left)
    return type(left) is type(right) and left == right


def check_value(value, schema, path):
    """递归核对 Action 参数的类型、范围和枚举值，错误中保留参数路径。"""
    kind = schema.get("type")
    valid = {
        "string": isinstance(value, str),
        "number": type(value) in (int, float),
        "boolean": type(value) is bool,
        "array": isinstance(value, list),
        "object": isinstance(value, dict),
    }.get(kind, False)
    if not valid:
        raise Blocked("ACTION_PARAMETER_TYPE: " + path)
    if kind == "number" and not math.isfinite(value):
        raise Blocked("ACTION_PARAMETER_NOT_FINITE: " + path)
    if kind == "string":
        for key, valid_length in (
            ("minLength", lambda limit: len(value) >= limit),
            ("maxLength", lambda limit: len(value) <= limit),
        ):
            if key in schema and (
                type(schema[key]) is not int or schema[key] < 0 or not valid_length(schema[key])
            ):
                raise Blocked("ACTION_PARAMETER_LENGTH: " + path)
    if kind == "array" and schema.get("items"):
        for i, item in enumerate(value):
            check_value(item, schema["items"], f"{path}[{i}]")
    if "enum" in schema:
        choices = schema["enum"]
        if not isinstance(choices, list) or not any(_enum_equal(value, item) for item in choices):
            raise Blocked("ACTION_PARAMETER_ENUM: " + path)


def replace_parameters(value, parameters, selections, source):
    """展开显式参数、选择规则与来源引用，返回不会修改原定义的副本。"""
    if isinstance(value, dict):
        if set(value) == {"$parameter"}:
            if value["$parameter"] not in parameters:
                raise Blocked("DATA_GAP: ACTION_PARAMETER " + value["$parameter"])
            return copy.deepcopy(parameters[value["$parameter"]])
        if set(value) == {"$selection"}:
            key = value["$selection"]
            if key not in selections or not selections[key].get("source"):
                raise Blocked("DATA_GAP: ACTION_SELECTION_RULE " + key)
            return copy.deepcopy(selections[key])
        if set(value) == {"$source"}:
            return source
        return {k: replace_parameters(v, parameters, selections, source) for k, v in value.items()}
    if isinstance(value, list):
        return [replace_parameters(v, parameters, selections, source) for v in value]
    return value


# 声明只映射固定角色，不接受表达式或运行时代码。
_LIST_EDIT_ROLES = {
    "observe": {"list": "string"},
    "append": {"list": "string"},
    "remove": {"list": "string", "index": "number"},
    "fill": {"list": "string", "index": "number", "value": "string"},
}


def _safe_list_edit_effects(effects):
    return (
        isinstance(effects, dict)
        and isinstance(effects.get("execution_risks"), dict)
        and effects.get("kind") in {"read", "page_interaction"}
        and effects.get("real_backend_write") is False
        and effects.get("operation") is None
        and not effects.get("creates_object")
        and all(value == "none" for value in effects.get("execution_risks", {}).values())
        and all(
            effects.get("execution_risks", {}).get(key) == "none"
            for key in ("financial", "billable", "real_messaging")
        )
    )


def _list_edit_contract(definition, registry, platform):
    """核对有版本的文本列表编排及成员权限，目录验证与展开共用同一契约。"""
    if not _safe_list_edit_effects(definition.get("effects")):
        raise Blocked("UNSAFE_LIST_EDIT_COMPOSITE")
    declarations = definition.get("list_edit")
    if not isinstance(declarations, dict) or set(declarations) != set(definition["members"]):
        raise Blocked("INVALID_LIST_EDIT_CONTRACT")
    config = declarations.get(platform)
    if (
        not isinstance(config, dict)
        or type(config.get("version")) is not int
        or config["version"] != 1
    ):
        raise Blocked("UNSUPPORTED_LIST_EDIT_VERSION")
    if set(config) != {"version", "before_parameter", "desired_parameter", "operations"}:
        raise Blocked("INVALID_LIST_EDIT_CONTRACT")
    schema = atomic_parameter_schema(definition, platform)
    names = [config["before_parameter"], config["desired_parameter"]]
    if (
        any(not isinstance(name, str) for name in names)
        or names[0] == names[1]
        or set(schema.get("properties", {})) != set(names)
        or set(schema.get("required", [])) != set(names)
        or any(schema["properties"][name].get("type") != "string" for name in names)
    ):
        raise Blocked("INVALID_LIST_EDIT_PARAMETERS")
    members = definition["members"][platform]
    if (
        len(members) != 4
        or any(
            not isinstance(member, dict)
            or set(member) != {"id", "action"}
            or not isinstance(member["id"], str)
            or not isinstance(member["action"], str)
            for member in members
        )
        or len({member["id"] for member in members}) != 4
    ):
        raise Blocked("INVALID_LIST_EDIT_MEMBERS")
    by_id = {member["id"]: member for member in members}
    operations = config["operations"]
    if not isinstance(operations, dict) or set(operations) != set(_LIST_EDIT_ROLES):
        raise Blocked("INVALID_LIST_EDIT_MAPPING")
    used = set()
    for role, fields in _LIST_EDIT_ROLES.items():
        operation = operations[role]
        if (
            not isinstance(operation, dict)
            or set(operation) != {"member", "parameters"}
            or not isinstance(operation["member"], str)
            or operation["member"] not in by_id
        ):
            raise Blocked("INVALID_LIST_EDIT_MAPPING")
        used.add(operation["member"])
        member = by_id[operation["member"]]
        action = registry["actions"].get(member["action"], {})
        variant = action.get("variants", {}).get(platform, {})
        if (
            action.get("project_id") != registry["project_id"]
            or action.get("kind") != "atomic"
            or not _safe_list_edit_effects(action.get("effects"))
            or not _safe_list_edit_effects(variant.get("effects"))
            or variant.get("op") not in {"wait", "click", "fill", "key"}
            or variant.get("after") in {"created", "submitted", "generated", "downloaded"}
            or (role == "observe" and variant.get("op") != "wait")
        ):
            raise Blocked("UNSAFE_LIST_EDIT_MEMBER")
        mapping = operation["parameters"]
        atom_schema = atomic_parameter_schema(action, platform)
        if atom_schema is not None and (
            set(names) & (input_references(variant) - set(atom_schema["properties"]))
        ):
            raise Blocked("PROTECTED_LIST_EDIT_PARAMETER_BINDING")
        if (
            not isinstance(mapping, dict)
            or set(mapping) != set(fields)
            or any(not isinstance(name, str) for name in mapping.values())
            or len(set(mapping.values())) != len(mapping)
            or atom_schema is None
            or set(mapping.values()) != set(atom_schema["properties"])
            or any(
                atom_schema["properties"][mapping[key]].get("type") != kind
                for key, kind in fields.items()
            )
        ):
            raise Blocked("INVALID_LIST_EDIT_MAPPING")
    if used != set(by_id):
        raise Blocked("INVALID_LIST_EDIT_MAPPING")
    return config, by_id


def _list_edit_members(definition, registry, platform, parameters):
    """确定性生成阶段前态明确的叶调用；空串、重复文本和顺序均保持原样。"""
    config, members = _list_edit_contract(definition, registry, platform)
    if any(
        registry["actions"][member["action"]].get("enabled", True) is not True
        for member in members.values()
    ):
        raise Blocked("UNKNOWN_ACTION_OR_DISABLED")

    def parse(name):
        try:
            value = json.loads(parameters[name])
        except (ValueError, TypeError, RecursionError):
            raise Blocked("INVALID_LIST_EDIT_JSON: " + name) from None
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            raise Blocked("INVALID_LIST_EDIT_JSON: " + name)
        if len(value) > MAX_STEPS:
            raise Blocked("ACTION_COMPOSITION_STEP_LIMIT")
        return value

    current = parse(config["before_parameter"])
    desired = parse(config["desired_parameter"])
    result = []

    def emit(role, **values):
        operation = config["operations"][role]
        values["list"] = json.dumps(current, ensure_ascii=False, separators=(",", ":"))
        result.append(
            {
                "id": f"{role}-{len(result)}",
                "action": members[operation["member"]]["action"],
                "parameters": {name: values[key] for key, name in operation["parameters"].items()},
            }
        )
        if len(result) > MAX_STEPS:
            raise Blocked("ACTION_COMPOSITION_STEP_LIMIT")

    emit("observe")
    while len(current) > len(desired):
        emit("remove", index=len(current) - 1)
        current.pop()
    while len(current) < len(desired):
        emit("append")
        current.append("")
    for index, value in enumerate(desired):
        if current[index] != value:
            emit("fill", index=index, value=value)
            current[index] = value
    emit("observe")
    return result


def validate_catalog(registry):
    """核对 Action 契约、组合成员及平台元数据的一致性。"""
    if registry.get("action_contract_version") is None:
        for definition in registry["actions"].values():
            if "list_edit" in definition:
                raise Blocked("LIST_EDIT_REQUIRES_ACTION_CONTRACT")
        return  # old immutable catalogs remain readable
    if registry["action_contract_version"] != 1:
        raise Blocked("UNSUPPORTED_ACTION_CONTRACT_VERSION")
    mirrors = registry.get("variant_metadata_version")
    if mirrors not in (None, 1):
        raise Blocked("UNSUPPORTED_VARIANT_METADATA_VERSION")
    for action_id, definition in registry["actions"].items():
        if (
            definition.get("id") != action_id
            or definition.get("project_id") != registry["project_id"]
        ):
            raise Blocked("ACTION_PROJECT_OR_ID_MISMATCH")
        for field in (
            "kind",
            "version",
            "business_name",
            "preconditions",
            "success_conditions",
            "recovery",
            "verification",
            "effects",
        ):
            if not definition.get(field):
                raise Blocked("ACTION_CONTRACT_FIELD_MISSING: " + field)
        if definition["kind"] == "composite":
            if not action_id.startswith(registry["project_id"] + "."):
                raise Blocked("COMPOSITE_NAMESPACE_MISMATCH")
            if not definition.get("parameter_schema") or not definition.get("members"):
                raise Blocked("INCOMPLETE_COMPOSITE_CONTRACT")
            for platform, members in definition["members"].items():
                if platform not in definition["parameter_schema"] or not members:
                    raise Blocked("INCOMPLETE_COMPOSITE_CONTRACT")
                for member in members:
                    if member.get("action") not in registry["actions"]:
                        raise Blocked("UNKNOWN_ACTION_IN_RECIPE")
            if "list_edit" in definition:
                for platform in definition["members"]:
                    _list_edit_contract(definition, registry, platform)
        elif definition["kind"] != "atomic":
            raise Blocked("UNKNOWN_ACTION_KIND")
        else:
            if "list_edit" in definition:
                raise Blocked("LIST_EDIT_REQUIRES_COMPOSITE")
            for platform in definition.get("variants", {}):
                atomic_parameter_schema(definition, platform)
        if definition["kind"] == "atomic" and mirrors == 1:
            for field, expected in variant_mirrors(definition).items():
                if definition.get(field) != expected:
                    raise Blocked("ACTION_VARIANT_METADATA_MISMATCH: " + action_id + ":" + field)


def _declared_names(definition, step, platform, field):
    value = definition.get(field, [])
    if isinstance(value, dict):
        value = value.get(platform, [])
    local = step.get(field, [])
    if any(
        not isinstance(v, list) or any(not isinstance(n, str) or not n for n in v)
        for v in (value, local)
    ):
        raise Blocked("INVALID_ACTION_REQUIREMENT: " + field)
    return set(value) | set(local)


def validate_route_requirements(
    steps, registry, inputs, *, identity=None, bindings=None, groups=()
):
    """检查已注册的前置动作、输入和对象绑定；后续步骤不能满足前面步骤的依赖。"""
    if bindings is not None and not isinstance(bindings, dict):
        raise Blocked("INVALID_INITIAL_BINDINGS")
    available_bindings = {
        key
        for key, value in (bindings or {}).items()
        if isinstance(key, str)
        and key
        and value is not None
        and not (isinstance(value, dict) and any(str(k).startswith("$") for k in value))
    }
    actions_seen = set()
    object_available = isinstance(identity, dict) and all(
        isinstance(identity.get(key), str) and identity[key].strip() for key in ("url", "object_id")
    )

    def check(definition, step):
        platform = inputs.get("platform")
        required_actions = _declared_names(definition, step, platform, "requires_actions")
        if required_actions - actions_seen:
            raise Blocked(
                "ACTION_PREDECESSOR_REQUIRED: "
                + step["id"]
                + ":"
                + ",".join(sorted(required_actions - actions_seen))
            )
        required_bindings = _declared_names(definition, step, platform, "requires_bindings")
        if required_bindings - available_bindings:
            raise Blocked(
                "ACTION_BINDING_NOT_PRODUCED: "
                + step["id"]
                + ":"
                + ",".join(sorted(required_bindings - available_bindings))
            )
        if (
            definition.get("requires_identity") or step.get("requires_identity")
        ) and not object_available:
            raise Blocked("ACTION_OBJECT_NOT_PRODUCED: " + step["id"])
        required_inputs = _declared_names(definition, step, platform, "required_inputs")
        if step.get("op") in {"fill", "key"} and isinstance(step.get("input"), str):
            required_inputs.add(step["input"])
        values = {**inputs, **step.get("input_overrides", {})}
        missing = [key for key in required_inputs if key not in values or values[key] is None]
        if missing:
            raise Blocked(
                "DATA_GAP: ACTION_REQUIRED_INPUT " + step["id"] + ":" + ",".join(sorted(missing))
            )

    for step in steps:
        for group in groups:
            if group["step_ids"] and group["step_ids"][0] == step["id"]:
                check(
                    registry["actions"][group["action_ref"]],
                    {
                        "id": group["id"],
                        "input_overrides": step.get("input_overrides", {}),
                    },
                )
        check(registry["actions"][step["action_ref"]], step)
        actions_seen.add(step["action_ref"])
        available_bindings.update(step.get("capture", {}))
        if step.get("after") == "created":
            object_available = True
        for group in groups:
            if group["step_ids"] and group["step_ids"][-1] == step["id"]:
                actions_seen.add(group["action_ref"])


def route_check_summary(plan):
    """汇总计划的显式依赖检查结果，用于发布前审阅。"""
    required = {e["id"] for case in plan.get("case_requirements", []) for e in case["expectations"]}
    mapped = {e["id"] for e in plan.get("case_expectations", [])}
    return {
        "kind": "preparation_route"
        if not mapped
        else "partial_checkpoints_bound"
        if required - mapped
        else "original_checkpoints_bound",
        "mapped_expectation_ids": sorted(mapped),
        "unmapped_expectation_ids": sorted(required - mapped),
        "case_pass_claimed": False,
        "browser_verified": False,
    }


def expand_calls(items, registry, base_inputs):
    """把计划中的业务 Action 调用展开为顺序原子步骤，并保留检查点归属。"""
    validate_catalog(registry)
    platform = base_inputs.get("platform")
    leaves, groups, aliases = [], [], {}
    seen_calls = set()

    def visit(item, lineage=(), inherited_inputs=None):
        if len(lineage) >= MAX_DEPTH:
            raise Blocked("ACTION_COMPOSITION_DEPTH_LIMIT")
        if not isinstance(item, dict) or not re.fullmatch(
            r"[A-Za-z0-9_.-]{1,100}", str(item.get("id", ""))
        ):
            raise Blocked("INVALID_ACTION_CALL_ID")
        action_id = item.get("action")
        definition = registry["actions"].get(action_id)
        if not definition or definition.get("enabled", True) is not True:
            raise Blocked("UNKNOWN_ACTION_OR_DISABLED")
        if action_id in lineage:
            raise Blocked("ACTION_COMPOSITION_CYCLE")
        call_id = item["id"]
        if call_id in seen_calls:
            raise Blocked("DUPLICATE_ACTION_CALL_ID")
        seen_calls.add(call_id)
        scoped = {**(inherited_inputs or {}), **item.get("_input_overrides", {})}
        if definition.get("kind", "atomic") == "atomic":
            allowed = {
                "id",
                "action",
                "arguments",
                "parameters",
                "selection",
                "expectation_ids",
                "_input_overrides",
                "_group_id",
            }
            if set(item) - allowed or platform not in definition.get("variants", {}):
                raise Blocked("UNKNOWN_ACTION_PLAN_FIELDS_OR_PLATFORM")
            leaf = copy.deepcopy(item)
            supplied = leaf.pop("parameters", {})
            if not isinstance(supplied, dict):
                raise Blocked("INVALID_ATOMIC_CALL_PARAMETERS")
            schema = atomic_parameter_schema(definition, platform)
            if supplied and schema is None:
                raise Blocked("ATOMIC_PARAMETERS_NOT_DECLARED")
            if schema is not None and "parameters" in item:
                if set(supplied) - schema["properties"].keys():
                    raise Blocked("UNKNOWN_ACTION_PARAMETER")
                variant = definition["variants"][platform]
                referenced = input_references(variant) | set(variant.get("required_inputs", []))
                if isinstance(variant.get("input"), str):
                    referenced.add(variant["input"])
                if set(supplied) - referenced:
                    raise Blocked("UNUSED_ATOMIC_PARAMETER")
                effective = {**base_inputs, **scoped, **supplied}
                for key in schema.get("required", []):
                    if key not in effective:
                        raise Blocked("DATA_GAP: ACTION_PARAMETER " + key)
                for key, field in schema["properties"].items():
                    if key in effective:
                        check_value(effective[key], field, key)
                scoped.update(copy.deepcopy(supplied))
            # Creation retains its canonical budget/recovery key.
            if lineage and definition["variants"][platform].get("after") == "created":
                leaf["id"] = "create-once"
            aliases[call_id] = leaf["id"]
            if scoped:
                leaf["_input_overrides"] = scoped
            leaves.append(leaf)
            if len(leaves) > MAX_STEPS:
                raise Blocked("ACTION_COMPOSITION_STEP_LIMIT")
            return
        if set(item) - {
            "id",
            "action",
            "parameters",
            "selections",
            "source",
            "checkpoints",
            "_input_overrides",
            "_group_id",
        }:
            raise Blocked("UNKNOWN_COMPOSITE_CALL_FIELDS")
        if not isinstance(item.get("source"), str) or not item["source"].strip():
            raise Blocked("ACTION_DATA_SOURCE_REQUIRED")
        if any(
            not isinstance(item.get(key, {}), dict)
            for key in ("parameters", "selections", "checkpoints")
        ):
            raise Blocked("INVALID_COMPOSITE_CALL_DATA")
        schema = definition["parameter_schema"].get(platform)
        if schema is None or platform not in definition["members"]:
            raise Blocked("UNKNOWN_ACTION_PLATFORM")
        parameters = {**base_inputs, **scoped, **item.get("parameters", {})}
        allowed = schema.get("properties", {})
        if set(item.get("parameters", {})) - set(allowed):
            raise Blocked("UNKNOWN_ACTION_PARAMETER")
        for key in schema.get("required", []):
            if key not in parameters:
                raise Blocked("DATA_GAP: ACTION_PARAMETER " + key)
        parameters = {k: v for k, v in parameters.items() if k in allowed}
        for key, value in parameters.items():
            check_value(value, allowed[key], key)
        selections = item.get("selections", {})
        expected_rules = set(definition.get("selection_parameters", []))
        if set(selections) != expected_rules:
            raise Blocked("DATA_GAP: ACTION_SELECTION_PARAMETERS")
        if any(
            not isinstance(rule, dict) or not rule.get("source") for rule in selections.values()
        ):
            raise Blocked("DATA_GAP: ACTION_SELECTION_RULE")
        members = (
            _list_edit_members(definition, registry, platform, parameters)
            if "list_edit" in definition
            else definition["members"][platform]
        )
        names = {member["id"] for member in members}
        if len(names) != len(members) or set(item.get("checkpoints", {})) - names:
            raise Blocked("INVALID_COMPOSITE_CHECKPOINT")
        start = len(leaves)
        group = {
            "id": call_id,
            "action_ref": action_id,
            "version": definition["version"],
            "source": item["source"],
        }
        groups.append(group)
        for member in members:
            child = replace_parameters(member, parameters, selections, item["source"])
            child_name = child["id"]
            child["id"] = call_id + "." + child_name
            child["_group_id"] = call_id
            child["_input_overrides"] = {
                **parameters,
                **child.get("_input_overrides", {}),
            }
            if child_name in item.get("checkpoints", {}):
                child["expectation_ids"] = item["checkpoints"][child_name]
            visit(child, (*lineage, action_id), scoped)
        group["step_ids"] = [leaf["id"] for leaf in leaves[start:]]

    for item in items:
        # Internal recipe fields cannot be supplied as plan overrides.
        if not isinstance(item, dict) or any(str(key).startswith("_") for key in item):
            raise Blocked("INTERNAL_ACTION_FIELD_NOT_PUBLIC")
        visit(item)
    return leaves, groups, aliases
