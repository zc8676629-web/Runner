"""在入队前展开固定模板与已保存文本，并绑定只读基准引用。

本模块不调用模型；未完成输入保留为草稿，完整快照通过哈希校验后才可执行。"""

import copy
import hashlib
import math
from pathlib import Path
from string import Formatter

from .engine import Blocked, digest

SNAPSHOT = "prepared_input_snapshot"
POLICY = "input_preparation"
RESERVED = {
    "$prepared_text",
    "$prepared_scenario",
    "$text_template",
    "$generate_text",
    "$model_text",
}


def _fail(reason):
    raise Blocked("INPUT_PREPARATION: " + reason)


def _has_marker(value):
    if isinstance(value, dict):
        return bool(RESERVED.intersection(value)) or any(_has_marker(v) for v in value.values())
    return isinstance(value, list) and any(_has_marker(v) for v in value)


def _payload(spec):
    return {key: spec.get(key, {} if key == "inputs" else []) for key in ("inputs", "actions")}


def text_store(project, root=None):
    """从产品配置定位预制文本仓库，避免跨产品读取输入资产。"""
    from .prepared_texts import PreparedTextStore

    location = Path(root) if root else project.path("runtime_directory") / "prepared-texts"
    if not location.is_absolute():
        location = project.workspace / location
    location = location.resolve()
    if not location.is_relative_to(project.workspace.resolve()):
        _fail("STORE_OUTSIDE_PROJECT")
    return PreparedTextStore(location, project_id=project.id)


def _render_templates(spec):
    """Only an explicit marker expands; ordinary braces remain test data."""
    result = copy.deepcopy(spec)
    rendered = []

    def render(value, context, path):
        if isinstance(value, dict):
            if "$text_template" in value:
                if set(value) != {"$text_template"} or not isinstance(value["$text_template"], str):
                    _fail("INVALID_TEMPLATE")
                template = value["$text_template"]
                used = {}
                try:
                    for _, key, fmt, conversion in Formatter().parse(template):
                        if key is not None and (
                            not key.isidentifier()
                            or fmt
                            or conversion
                            or key not in context
                            or type(context[key]) not in (str, int, float)
                            or (isinstance(context[key], float) and not math.isfinite(context[key]))
                        ):
                            _fail("TEMPLATE_PARAMETER_UNAVAILABLE: " + str(key))
                        if key is not None:
                            used[key] = context[key]
                    text = template.format_map(context)
                except (ValueError, KeyError) as error:
                    _fail("INVALID_TEMPLATE: " + type(error).__name__)
                if len(text) > 20000:
                    _fail("TEMPLATE_TOO_LONG")
                rendered.append(
                    {
                        "path": path,
                        "context": used,
                        "source_template": template,
                        "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
                    }
                )
                return text
            if set(value).intersection({"$prepared_scenario", "$generate_text", "$model_text"}):
                _fail("TEXT_NOT_PREPARED")
            return {k: render(v, context, [*path, k]) for k, v in value.items()}
        if isinstance(value, list):
            return [render(v, context, [*path, i]) for i, v in enumerate(value)]
        return copy.deepcopy(value)

    base = result.get("inputs", {})
    # Scalar source data is available without evaluating anything supplied in text.
    result["inputs"] = render(base, base, ["inputs"])
    actions = []
    for i, action in enumerate(result.get("actions", [])):
        context = dict(result["inputs"])
        for key in ("parameters", "overrides", "input_overrides", "_input_overrides"):
            context.update(action.get(key, {}))
        actions.append(render(action, context, ["actions", i]))
    result["actions"] = actions
    return result, rendered


def _at(value, path):
    for key in path:
        value = value[key]
    return value


def verify_snapshot(spec, project_id=None):
    """核对准备快照中的摘要、引用和上下文，拒绝已变化的输入。"""
    snapshot = spec.get(SNAPSHOT)
    if (
        not isinstance(snapshot, dict)
        or set(snapshot)
        != {
            "schema",
            "project_id",
            "strategy",
            "runtime_generation",
            "snapshot_hash",
            "assets",
            "templates",
        }
        or snapshot.get("schema") != 1
        or snapshot.get("strategy") != "plan_first"
        or snapshot.get("runtime_generation") is not False
    ):
        _fail("INVALID_SNAPSHOT")
    if (
        snapshot.get("project_id")
        != (project_id or spec.get("project_id", snapshot.get("project_id")))
        or not isinstance(snapshot.get("assets"), list)
        or not isinstance(snapshot.get("templates"), list)
    ):
        _fail("SNAPSHOT_PROJECT_OR_RECEIPTS_INVALID")
    sealed = {
        **_payload(spec),
        **{key: snapshot[key] for key in ("project_id", "assets", "templates")},
    }
    if snapshot["snapshot_hash"] != digest(sealed) or _has_marker(_payload(spec)):
        _fail("FROZEN_TEXT_CHANGED")
    for record in snapshot["assets"] + snapshot["templates"]:
        try:
            text = _at(spec, record["path"])
            if (
                not isinstance(text, str)
                or hashlib.sha256(text.encode()).hexdigest() != record["text_sha256"]
            ):
                _fail("FROZEN_TEXT_RECEIPT_MISMATCH")
        except (KeyError, TypeError, IndexError) as error:
            _fail("INVALID_TEXT_RECEIPT: " + type(error).__name__)
    from .prepared_texts import canonical

    for record in snapshot["assets"]:
        if record.get("project_id") != snapshot["project_id"]:
            _fail("ASSET_PROJECT_MISMATCH")
        body = {
            "schema": 1,
            **{key: record[key] for key in ("project_id", "scenario_id", "source", "context")},
            "text": _at(spec, record["path"]),
        }
        if hashlib.sha256(canonical(body)).hexdigest() != record.get("asset_id"):
            _fail("ASSET_PROVENANCE_CHANGED")
    for record in snapshot["templates"]:
        try:
            for _, key, fmt, conversion in Formatter().parse(record["source_template"]):
                if key is not None and (
                    not key.isidentifier() or fmt or conversion or key not in record["context"]
                ):
                    _fail("INVALID_TEMPLATE_RECEIPT")
            reproduced = record["source_template"].format_map(record["context"])
            if reproduced != _at(spec, record["path"]):
                _fail("TEMPLATE_PROVENANCE_CHANGED")
        except (KeyError, ValueError, AttributeError, TypeError) as error:
            _fail("INVALID_TEMPLATE_RECEIPT: " + type(error).__name__)
    return snapshot


def materialize_spec(spec, *, project, force=False):
    """展开预制文字和批准的模板，生成完整输入快照；缺少输入时保留准备错误。"""
    from .prepared_texts import validate_json

    validate_json(spec)
    if not isinstance(spec, dict):
        _fail("INVALID_SPEC")
    result = copy.deepcopy(spec)
    policy = result.get(POLICY)
    if policy is not None and (
        not isinstance(policy, dict)
        or set(policy) - {"strategy", "runtime_generation"}
        or policy.get("strategy") != "plan_first"
        or policy.get("runtime_generation", False) is not False
    ):
        _fail("RUNTIME_GENERATION_NOT_ALLOWED")
    enabled = force or policy is not None or SNAPSHOT in result or _has_marker(_payload(result))
    if not enabled:
        return result
    if result.get("auxiliary_review") is not None:
        _fail("LEGACY_SCREENING_NOT_PART_OF_PREPARED_EXECUTION")
    if SNAPSHOT in result:
        verify_snapshot(result, project.id)
        return result
    from .prepared_texts import resolve_prepared_spec

    resolved, receipts = resolve_prepared_spec(
        result, text_store(project, result.get("prepared_texts_root"))
    )
    resolved, templates = _render_templates(resolved)
    if _has_marker(_payload(resolved)):
        _fail("TEXT_NOT_PREPARED")
    snapshot = {
        "schema": 1,
        "project_id": project.id,
        "strategy": "plan_first",
        "runtime_generation": False,
        "assets": receipts,
        "templates": templates,
    }
    snapshot["snapshot_hash"] = digest(
        {
            **_payload(resolved),
            **{key: snapshot[key] for key in ("project_id", "assets", "templates")},
        }
    )
    resolved[SNAPSHOT] = snapshot
    return resolved


def verify_consumers(spec, steps, groups, registry):
    """核对每个文字消费步骤仍使用快照绑定的值与场景来源。"""
    snapshot = spec.get(SNAPSHOT)
    if not snapshot:
        return
    verify_snapshot(spec, registry.get("project_id", "example"))
    by_id = {s["id"]: s for s in steps}
    from .action_composition import input_references

    def owner_call(step):
        for call in spec.get("actions", []):
            if call["id"] == step["id"] or any(
                g["id"] == call["id"] and step["id"] in g["step_ids"] for g in groups
            ):
                return call
        return {}

    def consumed(step, key):
        definition = registry["actions"][step["action_ref"]]
        platform = spec["inputs"]["platform"]
        variant = definition["variants"][platform]
        declared = definition.get("required_inputs", {})
        declared = declared.get(platform, []) if isinstance(declared, dict) else declared
        names = input_references(variant) | set(variant.get("required_inputs", [])) | set(declared)
        names.update(definition.get("input_parameters", {}).get(platform, []))
        names.add(step.get("input"))
        return key in names or (
            key == "clarification_policy"
            and step.get("region") in {"brainstorm", "creative", "selling"}
        )

    for asset in snapshot["assets"] + snapshot["templates"]:
        path = asset["path"]
        if path[0] == "inputs":
            key = path[1]
            consumers = [step for step in steps if consumed(step, key)]
        elif path[0] == "actions" and len(path) > 3:
            owner = spec["actions"][path[1]]["id"]
            group = next((g for g in groups if g["id"] == owner), None)
            consumers = [by_id[k] for k in group["step_ids"]] if group else [by_id[owner]]
        else:
            _fail("TEXT_REFERENCE_OUTSIDE_INPUTS")
        for step in consumers:
            effective = {**spec.get("inputs", {}), **step.get("input_overrides", {})}
            if path[0] == "inputs":
                authored = owner_call(step)
                local_keys = set().union(
                    *(
                        set(authored.get(k, {}))
                        for k in (
                            "parameters",
                            "overrides",
                            "input_overrides",
                            "_input_overrides",
                        )
                    )
                )
                if path[1] in local_keys:
                    continue  # Genuine authored replacement, not composite inheritance.
            for key, expected in asset["context"].items():
                if key not in effective or digest(effective[key]) != digest(expected):
                    _fail("CONSUMER_CONTEXT_MISMATCH: " + step["id"] + "/" + key)


def rebind_readonly_baseline(spec, baseline, *, steps):
    """为只读基准任务绑定已确认的方案上下文，禁止带入未核对的旧对象输入。"""
    from .prepared_texts import validate_json

    if not steps or any(step.get("op") != "wait" for step in steps):
        _fail("BASELINE_BINDING_REQUIRES_READ_ONLY_ROUTE")
    result = copy.deepcopy(spec)
    prior = verify_snapshot(result) if SNAPSHOT in result else None
    validate_json(baseline)
    if not isinstance(baseline.get("data"), dict) or _has_marker(baseline["data"]):
        _fail("BASELINE_INPUTS_NOT_LITERAL")
    result.update(
        initial_identity=copy.deepcopy(baseline["identity"]),
        initial_bindings=copy.deepcopy(baseline["bindings"]),
        start_url=baseline["identity"]["url"],
        inputs=copy.deepcopy(baseline["data"]),
    )
    if prior is None:
        return result
    discarded = []
    snapshot = copy.deepcopy(prior)
    for field in ("assets", "templates"):
        retained = []
        for proof in snapshot[field]:
            try:
                unchanged = (
                    hashlib.sha256(_at(result, proof["path"]).encode()).hexdigest()
                    == proof["text_sha256"]
                )
            except (KeyError, IndexError, TypeError, AttributeError):
                unchanged = False
            if proof["path"][0] != "inputs" or unchanged:
                retained.append(proof)
            else:
                discarded.append({"path": proof["path"], "text_sha256": proof["text_sha256"]})
        snapshot[field] = retained
    snapshot["snapshot_hash"] = digest(
        {
            **_payload(result),
            **{key: snapshot[key] for key in ("project_id", "assets", "templates")},
        }
    )
    result[SNAPSHOT] = snapshot
    result["baseline_binding"] = {
        "source": "queue qualified latest baseline; read-only route",
        "original_snapshot_hash": prior["snapshot_hash"],
        "bound_snapshot_hash": snapshot["snapshot_hash"],
        "object_id": baseline["identity"]["object_id"],
        "baseline_data_hash": digest(baseline["data"]),
        "replaced_input_proofs": discarded,
    }
    verify_snapshot(result)
    return result


def bind_scenarios(spec, references, input_keys=None):
    """把批准的生成场景及上下文绑定到待准备任务，保持生成与执行分离。"""

    def visit(value, path):
        if isinstance(value, dict):
            if "$prepared_scenario" in value:
                scenario = value.get("$prepared_scenario")
                allowed = path and (
                    path[0] == "inputs"
                    or (path[0] == "actions" and len(path) >= 4 and path[2] == "parameters")
                )
                if (
                    set(value) != {"$prepared_scenario"}
                    or not allowed
                    or scenario not in references
                ):
                    _fail("SCENARIO_NOT_PREPARED_OR_INVALID_LOCATION")
                if input_keys is not None and path[-1] != input_keys.get(scenario):
                    _fail("SCENARIO_INPUT_KEY_MISMATCH")
                return copy.deepcopy(references[scenario])
            return {k: visit(v, [*path, k]) for k, v in value.items()}
        if isinstance(value, list):
            return [visit(v, [*path, i]) for i, v in enumerate(value)]
        return copy.deepcopy(value)

    return visit(spec, [])
