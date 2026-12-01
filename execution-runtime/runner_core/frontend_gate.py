"""按产品、平台和逐叶子证据检查前端资格，不将局部就绪扩散为全产品就绪。

schema1保留旧正式计划契约；schema2绑定冻结pin、稳定variant及observer/core来源。
资格文件可以在freeze后生成于外部，避免release manifest包含自身资格文件的哈希循环。
"""

import hashlib
import json
import re
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import urlsplit

from .engine import Blocked, digest


def _reject(reason):
    raise Blocked("FRONTEND_SCOPED_READINESS_" + reason)


def _sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _controlled_file(reference, document_path, workspace_root):
    if not isinstance(reference, dict) or not _sha(reference.get("sha256")):
        _reject("INVALID_FILE_REFERENCE")
    raw = reference.get("path")
    if (
        not isinstance(raw, str)
        or not raw
        or "\\" in raw
        or PurePosixPath(raw).is_absolute()
        or PureWindowsPath(raw).is_absolute()
        or PureWindowsPath(raw).drive
        or ".." in PurePosixPath(raw).parts
    ):
        _reject("UNSAFE_EVIDENCE_PATH")
    base = reference.get("base", "readiness")
    if base == "readiness":
        root = document_path.parent.resolve()
    elif base == "workspace" and workspace_root is not None:
        if not Path(workspace_root).is_absolute():
            _reject("CONTROLLED_BASE_MUST_BE_ABSOLUTE")
        root = Path(workspace_root).resolve()
    else:
        _reject("CONTROLLED_BASE_REQUIRED")
    try:
        path = (root / raw).resolve(strict=True)
        path.relative_to(root)
        if not path.is_file():
            _reject("EVIDENCE_MISSING")
        data = path.read_bytes()
    except (OSError, ValueError, RuntimeError):
        _reject("EVIDENCE_MISSING_OR_OUTSIDE_BASE")
    if not data or hashlib.sha256(data).hexdigest() != reference["sha256"]:
        _reject("EVIDENCE_HASH_MISMATCH")
    return data


MODULE_ASSET_SOURCES = frozenset(
    {"same-origin module entry asset", "same_origin_module_entry_scripts"}
)


def _entry_asset_version(scripts, environment):
    """静态资格和逐次观察共用同源入口校验，拒绝空、重复及非法资产。"""
    origin = urlsplit(environment)
    if not isinstance(scripts, list) or not scripts:
        _reject("FRONTEND_ENTRY_ASSETS_REQUIRED")
    for script in scripts:
        if not isinstance(script, str) or not script:
            _reject("FRONTEND_ENTRY_ASSETS_INVALID")
        parsed = urlsplit(script)
        same_origin = (parsed.scheme, parsed.netloc) == (origin.scheme, origin.netloc)
        relative_origin = script.startswith("/") and not script.startswith("//")
        if (
            not (same_origin or relative_origin)
            or parsed.username
            or parsed.password
            or parsed.fragment
            or not parsed.path.endswith((".js", ".mjs"))
        ):
            _reject("FRONTEND_ENTRY_ASSETS_INVALID")
    if len(scripts) != len(set(scripts)):
        _reject("FRONTEND_ENTRY_ASSETS_INVALID")
    return digest(sorted(scripts))


def observed_frontend_version_matches(plan, snapshot):
    """按显式module入口版本协议核对本次实际页面；旧版本来源维持原语义。"""
    version = plan.get("version_evidence")
    if (
        not isinstance(version, dict)
        or not isinstance(version.get("source"), str)
        or version["source"] not in MODULE_ASSET_SOURCES
    ):
        return True
    try:
        observed = snapshot.get("facts", {}).get("frontend_version", {})
        actual, expected = urlsplit(snapshot.get("url", "")), urlsplit(plan["environment"])
        if (
            not isinstance(observed, dict)
            or observed.get("source") not in MODULE_ASSET_SOURCES
            or expected.scheme not in {"http", "https"}
            or not expected.netloc
            or actual.username
            or actual.password
            or expected.username
            or expected.password
            or (actual.scheme, actual.netloc) != (expected.scheme, expected.netloc)
            or observed.get("environment", plan["environment"]) != plan["environment"]
        ):
            return False
        return _entry_asset_version(
            observed.get("entry_scripts"), plan["environment"]
        ) == version.get("version")
    except (Blocked, AttributeError, TypeError, ValueError, KeyError):
        return False


def _frontend_version(plan, readiness, document_path, workspace_root):
    item = readiness.get("frontend_version")
    supplied = plan.get("version_evidence")
    if item is None and isinstance(supplied, dict):
        item = {
            "value": supplied.get("version"),
            "observed_at": supplied.get("observed_at"),
            "proof": supplied.get("source"),
        }
    if (
        not isinstance(item, dict)
        or not isinstance(item.get("value"), str)
        or not item["value"].strip()
        or item["value"].strip().lower()
        in {"ready", "true", "dev", "development", "test", "testing", "prod", "production"}
        or not isinstance(item.get("observed_at"), str)
        or not item["observed_at"].strip()
    ):
        _reject("FRONTEND_VERSION_EVIDENCE_REQUIRED")
    data = _controlled_file(item.get("proof"), document_path, workspace_root)
    try:
        observed = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        _reject("FRONTEND_VERSION_PROOF_INVALID")
    if (
        not isinstance(observed, dict)
        or observed.get("version") != item["value"]
        or observed.get("observed_at") != item["observed_at"]
        or observed.get("environment") != plan.get("environment")
        or not isinstance(observed.get("source"), str)
        or not observed["source"].strip()
    ):
        _reject("FRONTEND_VERSION_PROOF_MISMATCH")
    if observed["source"] in MODULE_ASSET_SOURCES:
        if (
            _entry_asset_version(observed.get("entry_scripts"), plan["environment"])
            != item["value"]
        ):
            _reject("FRONTEND_ENTRY_ASSET_VERSION_MISMATCH")
    if supplied is not None and (
        not isinstance(supplied, dict)
        or supplied.get("version") != item["value"]
        or not supplied.get("observed_at")
        or not supplied.get("source")
    ):
        _reject("PLAN_FRONTEND_VERSION_MISMATCH")
    return item["value"]


def _validate_leaf_proof(data, leaf, readiness, version, expected_sources):
    try:
        proof = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        _reject("LEAF_PROOF_INVALID")
    if (
        not isinstance(proof, dict)
        or type(proof.get("schema")) is not int
        or proof["schema"] != 2
        or proof.get("kind") != "runner_live_qualification"
        or proof.get("status") != "completed"
    ):
        _reject("LEAF_PROOF_INVALID")
    if any(proof.get(key) != readiness[key] for key in ("product_id", "environment", "platform")):
        _reject("LEAF_PROOF_SCOPE_MISMATCH")
    if proof.get("frontend_version") != version:
        _reject("LEAF_PROOF_VERSION_MISMATCH")
    sources = proof.get("qualification_sources")
    normalized_sources = {
        key: value.get("sha256") if isinstance(value, dict) else value
        for key, value in expected_sources.items()
    }
    if sources != normalized_sources:
        _reject("LEAF_PROOF_SOURCE_MISMATCH")
    actions = proof.get("actions")
    if not isinstance(actions, list) or not actions:
        _reject("LEAF_PROOF_ACTIONS_REQUIRED")
    by_action = {}
    for action in actions:
        if (
            not isinstance(action, dict)
            or not isinstance(action.get("action_ref"), str)
            or not action["action_ref"]
            or not _sha(action.get("variant_sha256"))
            or action.get("status") != "verified"
        ):
            _reject("LEAF_PROOF_ACTION_INVALID")
        if action["action_ref"] in by_action:
            _reject("LEAF_PROOF_DUPLICATE_ACTION")
        by_action[action["action_ref"]] = action["variant_sha256"]
    if by_action.get(leaf["action_ref"]) != leaf["variant_sha256"]:
        _reject("LEAF_PROOF_ACTION_MISMATCH")


def validate_scoped_readiness(plan, readiness, document_path, *, workspace_root=None):
    """检查schema2逐叶资格并返回本次许可摘要；无网络调用，不修改计划。

    plan每叶action_variant_sha256来自冻结原始variant，frontend_qualification_sources
    则提供observer/core预期摘要。证据路径默认相对资格文件，可用base=workspace
    显式选调用方受控根；拒绝绝对路径、上级路径及越界symlink。
    """
    if not Path(document_path).is_absolute():
        _reject("DOCUMENT_PATH_MUST_BE_ABSOLUTE")
    document_path = Path(document_path).resolve()
    if not isinstance(readiness, dict) or type(readiness.get("schema_version")) is not int:
        _reject("INVALID_SCHEMA")
    if readiness["schema_version"] != 2:
        _reject("INVALID_SCHEMA")
    for key, expected in (
        ("product_id", plan.get("project_id")),
        ("platform", plan.get("inputs", {}).get("platform")),
        ("environment", plan.get("environment")),
    ):
        if not isinstance(expected, str) or not expected or readiness.get(key) != expected:
            _reject("SCOPE_MISMATCH: " + key)
    pin = plan.get("action_pin")
    gate_pin = readiness.get("action_pin")
    pin_fields = {"version", "registry_hash", "release_manifest_hash"}
    if (
        not isinstance(pin, dict)
        or not isinstance(gate_pin, dict)
        or not pin_fields <= pin.keys()
        or set(gate_pin) != pin_fields
        or not isinstance(pin.get("version"), str)
        or not pin["version"]
        or not all(_sha(pin.get(key)) for key in pin_fields - {"version"})
        or any(pin[key] != gate_pin[key] for key in pin_fields)
    ):
        _reject("ACTION_PIN_MISMATCH")
    expected_sources = plan.get("frontend_qualification_sources")
    sources = readiness.get("qualification_sources")
    if (
        not isinstance(expected_sources, dict)
        or not isinstance(sources, dict)
        or set(expected_sources) != {"observer", "core"}
        or set(sources) != {"observer", "core"}
    ):
        _reject("QUALIFICATION_SOURCES_REQUIRED")
    for name in ("observer", "core"):
        expected = expected_sources[name]
        expected = expected.get("sha256") if isinstance(expected, dict) else expected
        if (
            not _sha(expected)
            or not isinstance(sources[name], dict)
            or sources[name].get("sha256") != expected
        ):
            _reject("QUALIFICATION_SOURCE_MISMATCH: " + name)
        _controlled_file(sources[name], document_path, workspace_root)
    version = _frontend_version(plan, readiness, document_path, workspace_root)
    leaves = readiness.get("verified_leaves")
    if not isinstance(leaves, list) or not leaves:
        _reject("VERIFIED_LEAVES_REQUIRED")
    qualified = {}
    for leaf in leaves:
        if (
            not isinstance(leaf, dict)
            or not isinstance(leaf.get("action_ref"), str)
            or not leaf["action_ref"]
            or leaf.get("platform") != readiness["platform"]
            or not _sha(leaf.get("variant_sha256"))
        ):
            _reject("INVALID_VERIFIED_LEAF")
        key = leaf["action_ref"]
        if key in qualified:
            _reject("DUPLICATE_VERIFIED_LEAF")
        proof_data = _controlled_file(leaf.get("proof"), document_path, workspace_root)
        _validate_leaf_proof(proof_data, leaf, readiness, version, expected_sources)
        qualified[key] = leaf["variant_sha256"]
    steps = plan.get("steps")
    if not isinstance(steps, list) or not steps:
        _reject("PLAN_LEAVES_REQUIRED")
    selected = []
    for step in steps:
        if (
            not isinstance(step, dict)
            or step.get("kind") == "composite"
            or any(key in step for key in ("members", "steps"))
        ):
            _reject("EXPANDED_LEAF_REQUIRED")
        action = step.get("action_ref")
        if (
            not isinstance(action, str)
            or action not in qualified
            or not _sha(step.get("action_variant_sha256"))
            or qualified[action] != step["action_variant_sha256"]
        ):
            _reject("ACTION_NOT_VALIDATED: " + str(action))
        selected.append(action)
    return {
        "schema_version": 2,
        "scope": "listed_leaf_variants_only",
        "product_id": readiness["product_id"],
        "platform": readiness["platform"],
        "frontend_version": version,
        "action_refs": list(dict.fromkeys(selected)),
        "full_product_ready": False,
    }


def _require_legacy_ready(plan, readiness):
    if readiness.get("status") != "ready":
        raise Blocked("FRONTEND_INTEGRATION_NOT_READY")
    if readiness.get("action_version") != plan.get("action_pin", {}).get("version"):
        raise Blocked("FRONTEND_ADAPTATION_VERSION_MISMATCH")
    evidence = readiness.get("evidence", {})
    for key in ("frontend_version", "element_collection", "minimal_validation"):
        item = evidence.get(key)
        if not isinstance(item, dict) or not item.get("observed_at"):
            raise Blocked("FRONTEND_READINESS_EVIDENCE_MISSING: " + key)
        file = item.get("path")
        if not file or not Path(file).is_file() or not Path(file).stat().st_size:
            raise Blocked("FRONTEND_READINESS_EVIDENCE_MISSING: " + key)
    by_platform = readiness.get("verified_actions_by_platform")
    verified = set(
        by_platform.get(plan.get("inputs", {}).get("platform"), [])
        if isinstance(by_platform, dict)
        else readiness.get("verified_actions", [])
    )
    if not plan.get("steps") or any(
        not s.get("action_ref") or s["action_ref"] not in verified for s in plan["steps"]
    ):
        raise Blocked("FRONTEND_ACTION_NOT_VALIDATED")


def require_ready(plan, *, readiness_base=None, workspace_root=None):
    """按文件schema检查前端资格；schema2显式文件也适用于无case的技术计划。

    相对资格文件需显式readiness_base，不依赖cwd。未声明schema的旧文档按schema1
    兼容；无case且无文件返回None只表示不作正式资格声明，绝非全产品ready。
    """
    if not plan.get("case_ids") and not plan.get("frontend_readiness_file"):
        return None
    from .projects import load_project

    raw = plan.get("frontend_readiness_file")
    if not raw:
        raw = load_project(plan.get("project_id", "example")).path("readiness_file")
    path = Path(raw)
    if not path.is_absolute():
        if readiness_base is None:
            raise Blocked("FRONTEND_READINESS_CONTROLLED_BASE_REQUIRED")
        if not Path(readiness_base).is_absolute():
            raise Blocked("FRONTEND_READINESS_CONTROLLED_BASE_MUST_BE_ABSOLUTE")
        base = Path(readiness_base).resolve()
        path = (base / path).resolve()
        try:
            path.relative_to(base)
        except ValueError:
            raise Blocked("FRONTEND_READINESS_PATH_OUTSIDE_BASE") from None
    try:
        readiness = json.loads(path.read_text())
    except (OSError, ValueError):
        raise Blocked("FRONTEND_READINESS_EVIDENCE_MISSING") from None
    if not isinstance(readiness, dict):
        raise Blocked("FRONTEND_READINESS_INVALID_SCHEMA")
    schema = readiness.get("schema_version", 1)
    if type(schema) is not int or schema not in (1, 2):
        raise Blocked("FRONTEND_READINESS_UNSUPPORTED_SCHEMA")
    if schema == 2:
        return validate_scoped_readiness(plan, readiness, path, workspace_root=workspace_root)
    if not plan.get("case_ids"):
        return None
    _require_legacy_ready(plan, readiness)
    return None
