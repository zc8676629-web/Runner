"""为每条用例保存可追溯的文字事实和对象身份。

证据包采用不可覆盖发布；截图可缺失，但完成条件、输入和原预期必须能对应。"""

import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from .contracts import display_identity
from .engine import digest


def dom_contract_digest(step):
    """对DOM完整预期与URL后置子集生成跨Python/浏览器一致的定义摘要。"""
    definition = {
        "expect": step.get("expect", []),
        "expect_query": step.get("expect_query"),
        "expect_route_path": step.get("expect_route_path"),
    }
    raw = json.dumps(definition, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def text_shape(value):
    """只记录字符串类型及浏览器UTF-16长度，不存敏感字段原文。"""
    return {"type": "string", "length": len(value.encode("utf-16-le")) // 2}


def dom_contract_matches(step, facts, url):
    """核对完整定义摘要、独立非空DOM事实及真实URL后置，不能仅凭after标记通过。"""
    if not isinstance(facts, dict):
        return False
    conditions = step.get("expect")
    contract = facts.get("dom_contract", {})
    if (
        not isinstance(conditions, list)
        or not conditions
        or not isinstance(contract, dict)
        or contract.get("schema") != 1
        or contract.get("definition_sha256") != dom_contract_digest(step)
        or not isinstance(contract.get("checks"), list)
        or len(contract["checks"]) != len(conditions)
    ):
        return False
    for field in ("route_path", "expect_route_path"):
        if step.get(field) and urlsplit(url).path != step[field]:
            return False
    for condition, actual in zip(conditions, contract["checks"]):
        if not isinstance(condition, dict) or not isinstance(actual, dict):
            return False
        expected = {
            key: value
            for key, value in condition.items()
            if key in {"count", "visible_count", "visible", "disabled", "checked", "numeric_min"}
        }
        for key in ("text", "exact_text", "own_text", "value", "name", "title"):
            if key in condition:
                if not isinstance(condition[key], str):
                    return False
                expected[key] = text_shape(condition[key])
        if (
            actual.get("scope") != condition.get("scope", "document")
            or actual.get("selector") != condition.get("selector")
            or actual.get("dialog_title") != ((condition.get("dialog_title") or "")[:80] or None)
            or actual.get("filter_label") != (condition.get("filter_label") or None)
            or actual.get("field_key") != (condition.get("field_key") or None)
            or actual.get("expected") != expected
            or actual.get("passed") is not True
            or actual.get("failed_fields") != []
        ):
            return False
        counts = actual.get("actual", {})
        if not isinstance(counts, dict):
            return False
        total, shown = counts.get("total"), counts.get("visible_count")
        if type(total) is not int or type(shown) is not int or not 0 <= shown <= total:
            return False
        if "numeric_min" in condition:
            minimum, value = condition["numeric_min"], counts.get("numeric_value")
            if (
                type(minimum) is not int
                or not 0 <= minimum <= 9007199254740991
                or type(condition.get("count")) is not int
                or condition["count"] != 1
                or total != 1
                or counts.get("numeric_parse_status") != "parsed"
                or type(value) is not int
                or not 0 <= value <= 9007199254740991
                or value < minimum
            ):
                return False
        if "count" in condition and total != condition["count"]:
            return False
        if "visible_count" in condition and shown != condition["visible_count"]:
            return False
        if "count" not in condition and "visible_count" not in condition and not total:
            return False
    required_query = step.get("expect_query") or {}
    if not isinstance(required_query, dict):
        return False
    query = {}
    for key, value in parse_qsl(urlsplit(url).query, keep_blank_values=True):
        query.setdefault(key, value)  # URLSearchParams.get uses the first occurrence.
    expected_checks = []
    for key, value in required_query.items():
        if not isinstance(value, str) or query.get(key) != value:
            return False
        expected_checks.append(
            {"key": key, "expected": text_shape(value), "actual": text_shape(value), "passed": True}
        )
    return contract.get("query_checks") == expected_checks


def proof_identity_matches(plan, identity, url, inputs):
    """从安装产品模块取得身份协议；旧产品默认保持完整URL严格相等。"""
    from .projects import load_project

    try:
        adapter = load_project(plan.get("project_id", "example")).adapter
        validator = getattr(adapter, "proof_identity_matches", None)
        if validator is not None:
            return validator(plan, identity, url, inputs) is True
        return url == identity.get("url")
    except (ValueError, TypeError, KeyError, RuntimeError):
        return False


def step_identity(plan, state, step, proof):
    """受控跨页路线按本步身份和页面族核证据，不能用最终父页面替代子对象。"""
    if not state.get("page_handoffs"):
        return state.get("identity")
    if not any(item.get("page_handoff") for item in plan.get("steps", [])):
        return None
    entry = state.get("identity_by_step", {}).get(step["id"])
    if not isinstance(entry, dict) or entry.get("page_binding") != proof.get("page_binding"):
        return None
    binding = entry.get("page_binding") or {}
    rows = binding.get("family", [])
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        return None
    family = {row.get("target_id"): row for row in rows}
    root, active = binding.get("root_target_id"), binding.get("active_target_id")
    if (
        len(family) != len(rows)
        or root not in family
        or active not in family
        or family[root].get("parent_target_id") is not None
    ):
        return None
    events = state["page_handoffs"]
    if not isinstance(events, list) or not all(
        isinstance(event, dict) and event.get("root_target_id") == root for event in events
    ):
        return None
    if active != root:
        child = family[active]
        if not any(
            event.get("status") == "bound"
            and event.get("target_id") == active
            and child.get("creation_fence_id") == event.get("handoff_id")
            and child.get("command_id") == event.get("command_id")
            and child.get("intent_id") == event.get("intent_id")
            and child.get("creation_verified") is True
            and child.get("parent_target_id") == event.get("source_target_id")
            for event in events
        ):
            return None
    return entry.get("identity")


def proof_status(plan, state, step, record):
    """核对步骤证据的条件、输入、对象及实际事实，返回证据匹配状态。"""
    proof = record.get("verification", {})
    if (
        not proof
        or not proof.get("observed_at")
        or proof.get("condition") != step["after"]
        or proof.get("condition_met") is not True
        or proof.get("identity_ok") is not True
    ):
        return "EVIDENCE_MISSING"
    url = proof.get("url", "")
    if not isinstance(url, str) or not url.startswith(plan.get("environment", "INVALID")):
        return "EVIDENCE_MISMATCH"
    from .frontend_gate import observed_frontend_version_matches

    if not observed_frontend_version_matches(plan, {"url": url, "facts": record.get("facts", {})}):
        return "EVIDENCE_MISMATCH"
    expected_inputs = {**plan.get("inputs", {}), **step.get("input_overrides", {})}
    if proof.get("input_hash") != digest(expected_inputs):
        return "EVIDENCE_MISMATCH"
    if step["after"] == "inspected":
        checks = record.get("facts", {}).get("checks", [])
        if len(checks) != len(step.get("assertions", [])) or not checks:
            return "EVIDENCE_MISSING"
        for expected, actual in zip(step["assertions"], checks):
            rows = actual.get("observed", [])
            if actual.get("check") != expected or len(rows) != expected["count"]:
                return "EVIDENCE_MISMATCH"
            for row in rows:
                if any(
                    key in expected and row.get(key) != expected[key]
                    for key in ("value", "disabled")
                ):
                    return "EVIDENCE_MISMATCH"
                if "text" in expected and expected["text"] not in row.get("text", ""):
                    return "EVIDENCE_MISMATCH"
                if "absent_text" in expected and expected["absent_text"] in row.get("text", ""):
                    return "EVIDENCE_MISMATCH"
    elif step["after"] == "dom_checked":
        if not dom_contract_matches(step, record.get("facts", {}), url):
            return "EVIDENCE_MISMATCH"
    elif not (
        record.get("facts")
        or proof.get("bindings")
        or proof.get("visible_text")
        or proof.get("identity")
    ):
        return "EVIDENCE_MISSING"
    identity = step_identity(plan, state, step, proof)
    if not identity and (
        plan.get("target_kind", "object") == "object" or step["after"] == "dom_checked"
    ):
        return "EVIDENCE_MISMATCH"
    if identity:
        if proof.get("identity"):
            if proof["identity"] != identity or not proof_identity_matches(
                plan, identity, url, expected_inputs
            ):
                return "EVIDENCE_MISMATCH"
        else:
            created = state.get("actions", {}).get("create-once", {}).get("verification", {})
            if (
                not proof.get("form_visible")
                or created.get("identity") != identity
                or not created.get("observed_at")
                or proof["observed_at"] > created["observed_at"]
            ):
                return "EVIDENCE_MISMATCH"
    return "PASS"


def write_once(path, text):
    """不可覆盖地发布证据文件；已有内容不同则报错，保留用户编辑。"""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", dir=path.parent, delete=False, encoding="utf-8"
        ) as file:
            temporary = Path(file.name)
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        try:
            os.link(temporary, path)  # publish atomically, never replace existing edits
        except FileExistsError:
            if path.read_text() != text:
                raise OSError("EVIDENCE_FILE_MODIFIED") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def store_case(root, plan, state, case):
    """为单条用例生成独立 JSON 与 Markdown 证据包，失败保留可追溯原因。"""
    packet = {
        "schema": 1,
        "run_id": root.name,
        "project_id": plan.get("project_id", "example"),
        "case": case,
        "object": display_identity(state),
        "platform": plan.get("inputs", {}).get("platform"),
        "product_version_evidence": plan.get("version_evidence"),
        "action_version": plan.get("action_pin"),
        "case_catalog": plan.get("case_catalog"),
        "target_kind": plan.get("target_kind", "object"),
        "check_definitions": [
            s for s in plan["steps"] if s["id"] in {e.get("step_id") for e in case["expectations"]}
        ],
        "state_path": str(root / "state.json"),
        "plan_hash": digest(plan),
        "state_hash": digest(state),
        "route_status": state.get("status"),
        "rule": (
            "case verdict uses the complete case inventory; route completion is not case PASS"
        ),
    }
    fingerprint = digest(packet)
    folder = (
        root
        / "case-evidence"
        / (re.sub(r"[^\w.-]", "-", case["case_id"])[:60] + "-" + digest(case["case_id"])[:8])
    )
    folder.mkdir(parents=True, exist_ok=True)
    json_file, md_file = (
        folder / (fingerprint + ".json"),
        folder / (fingerprint + ".md"),
    )
    lines = [
        "# " + case["case_id"] + " — " + case.get("title", ""),
        "",
        "结果：" + case["result"],
        "",
        "项目：" + packet["project_id"],
        "运行：" + root.name,
        "方案／对象：" + json.dumps(packet["object"], ensure_ascii=False),
        "平台：" + str(packet["platform"]),
        "产品版本依据：" + json.dumps(packet["product_version_evidence"], ensure_ascii=False),
        "动作版本：" + json.dumps(packet["action_version"], ensure_ascii=False),
        "",
        "完整预期与实际观察：",
        "",
    ]
    for check in case["expectations"]:
        proof = check.get("verification") or {}
        lines.extend(
            [
                "- " + check["id"] + "：" + check["result"],
                "  原预期：" + check["original"],
                "  检查步骤：" + str(check.get("step_id")),
                "  检查时间：" + str(proof.get("observed_at")),
                "  观察页面：" + str(proof.get("url")),
                "  实际值与证据：",
                "",
                "```json",
                json.dumps(
                    {
                        "verification": proof,
                        "facts": check.get("facts", {}),
                        "last_observation": check.get("last_observation"),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                "```",
                "",
            ]
        )
    lines.extend(
        [
            "截图按有界异步策略保存；缺图不替代文字证据，也不阻塞执行。",
            "记录指纹：" + fingerprint,
            "",
        ]
    )
    write_once(json_file, json.dumps(packet, ensure_ascii=False, indent=2) + "\n")
    write_once(md_file, "\n".join(lines))
    return {
        "json": str(json_file),
        "markdown": str(md_file),
        "sha256": hashlib.sha256(json_file.read_bytes()).hexdigest(),
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
