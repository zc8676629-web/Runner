"""绑定正式用例目录及其哈希，防止执行时悄悄换用例或丢失独立预期。"""

import hashlib
import json
from pathlib import Path

from .engine import Blocked


def bind_catalog(reference, case_ids):
    """加载正式用例并将版本与原预期绑定到计划。"""
    if not case_ids:
        return []
    if not isinstance(reference, dict) or not reference.get("path") or not reference.get("sha256"):
        raise Blocked("CASE_CATALOG_REQUIRED")
    try:
        raw = Path(reference["path"]).read_bytes()
        catalog = json.loads(raw)
    except (OSError, ValueError):
        raise Blocked("CASE_CATALOG_UNREADABLE") from None
    if hashlib.sha256(raw).hexdigest() != reference["sha256"]:
        raise Blocked("CASE_CATALOG_CHANGED")
    cases = catalog.get("cases", []) if isinstance(catalog, dict) else None
    if (
        not isinstance(cases, list)
        or any(not isinstance(c, dict) or not isinstance(c.get("case_id"), str) for c in cases)
        or len({case["case_id"] for case in cases}) != len(cases)
    ):
        raise Blocked("INVALID_CASE_CATALOG")
    selected = []
    for case_id in case_ids:
        case = next((c for c in cases if c["case_id"] == case_id), None)
        if (
            not case
            or not case.get("expectations")
            or not isinstance(case.get("title"), str)
            or not case["title"].strip()
        ):
            raise Blocked("CASE_REQUIREMENTS_MISSING: " + case_id)
        checks = case["expectations"]
        if (
            not isinstance(checks, list)
            or any(not isinstance(e, dict) or not isinstance(e.get("id"), str) for e in checks)
            or len({e["id"] for e in checks}) != len(checks)
            or any(
                not isinstance(e.get("original"), str) or not e["original"].strip() for e in checks
            )
        ):
            raise Blocked("INVALID_CASE_REQUIREMENTS: " + case_id)
        selected.append(case)
    return selected


def verify_catalog(plan):
    """运行前核对用例文件摘要和所需用例，防止执行来源变化。"""
    if not plan.get("case_ids"):
        return
    version = plan.get("version_evidence")
    if (
        not isinstance(version, dict)
        or not version.get("version")
        or not version.get("source")
        or not version.get("observed_at")
    ):
        raise Blocked("PRODUCT_VERSION_EVIDENCE_REQUIRED")
    cases = bind_catalog(plan.get("case_catalog"), plan["case_ids"])
    kind = plan.get("target_kind", "object")
    if kind not in {"object", "form", "page"}:
        raise Blocked("UNKNOWN_CASE_TARGET_KIND")
    if (
        kind == "object"
        and not plan.get("initial_identity")
        and not any(s.get("after") == "created" for s in plan["steps"])
    ):
        raise Blocked("CASE_OBJECT_BINDING_REQUIRED")
    if cases != plan.get("case_requirements"):
        raise Blocked("CASE_REQUIREMENTS_CHANGED")
    for expected in plan.get("case_expectations", []):
        case = next((c for c in cases if c["case_id"] == expected["case_id"]), None)
        original = (
            next((e for e in case["expectations"] if e["id"] == expected["id"]), None)
            if case
            else None
        )
        if not original or original["original"] != expected["original"]:
            raise Blocked("ORIGINAL_EXPECTATION_MISMATCH")
