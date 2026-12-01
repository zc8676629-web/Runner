"""按每条用例的独立预期汇总执行事实并生成本地报告。

动作完成、证据完整、语义审核和最终结论分别记录；本模块不回写正式用例文件。"""

import json
from pathlib import Path

from .contracts import display_identity
from .engine import atomic_json


def summarize(plan, state, evidence_path, *, first_failures=(), findings=(), auxiliary_jobs=()):
    """将步骤状态映射到各用例的独立预期，不用公共流程完成替代缺失检查。"""
    from .bug_drafts import validate_finding
    from .case_evidence import proof_status
    from .projects import finding_identity

    accepted, rejected = [], []
    for finding in findings:
        try:
            validate_finding(finding)
            if finding.get("project_id", "example") != plan.get("project_id", "example"):
                raise ValueError("FINDING_PROJECT_MISMATCH")
            expected = next(
                e
                for e in plan.get("case_expectations", [])
                if e["id"] == finding.get("expectation_id")
                and e["case_id"] == finding.get("case_id")
            )
            if expected["original"] != finding["expected"] or finding_identity(finding)["url"] != (
                state.get("identity") or {}
            ).get("url"):
                raise ValueError("FINDING_EXPECTATION_OR_IDENTITY_MISMATCH")
            accepted.append(finding)
        except (ValueError, KeyError, StopIteration, TypeError) as error:
            rejected.append(
                {
                    "id": finding.get("id") if isinstance(finding, dict) else None,
                    "error": str(error),
                }
            )
    results = []
    for expectation in plan.get("case_expectations", []):
        step = next((s for s in plan["steps"] if s["id"] == expectation["step_id"]), None)
        record = state.get("actions", {}).get(expectation["step_id"], {})
        matched = bool(step) and expectation.get("condition") == step["after"]
        # Unknown semantic/manual checks remain unverified even when a common
        # creation or generation route has successfully completed.
        status = "NOT_EXECUTED"
        if matched and expectation.get("method") == "deterministic":
            if record.get("status") == "verified":
                status = proof_status(plan, state, step, record)
            elif state.get("status") == "blocked" and step["id"] in state.get("reason", ""):
                status = "BLOCKED"
        confirmed = [
            f
            for f in accepted
            if f["expectation_id"] == expectation["id"] and f["case_id"] == expectation["case_id"]
        ]
        if confirmed:
            status = "FAIL"
        results.append(
            {
                **expectation,
                "result": status,
                "evidence": evidence_path,
                "facts": record.get("facts", {}),
                "action_status": record.get("status"),
                "verification": record.get("verification"),
                "last_observation": record.get("last_observation"),
                "confirmed_findings": [f["id"] for f in confirmed],
            }
        )
    cases = []
    for case_id in plan.get("case_ids", []):
        checks = [r for r in results if r["case_id"] == case_id]
        inventory = next(
            (c for c in plan.get("case_requirements", []) if c["case_id"] == case_id),
            None,
        )
        if inventory:
            originals = {e["id"]: e["original"] for e in inventory["expectations"]}
            for check in checks:
                if originals.get(check["id"]) != check["original"] and check["result"] != "FAIL":
                    check["result"] = "EVIDENCE_MISMATCH"
            for original in inventory["expectations"]:
                if not any(r["id"] == original["id"] for r in checks):
                    missing = {
                        **original,
                        "case_id": case_id,
                        "result": "NOT_EXECUTED",
                        "evidence": None,
                    }
                    checks.append(missing)
                    results.append(missing)
            valid_inventory = {r["id"]: r["original"] for r in checks} == {
                e["id"]: e["original"] for e in inventory["expectations"]
            }
        else:
            valid_inventory = False
        if any(r["result"] == "FAIL" for r in checks):
            status = "FAIL"
        elif (
            valid_inventory
            and plan.get("version_evidence")
            and checks
            and all(r["result"] == "PASS" for r in checks)
        ):
            status = "PASS"
        else:
            status = "INCOMPLETE"
        cases.append(
            {
                "case_id": case_id,
                "title": inventory.get("title", "") if inventory else "",
                "result": status,
                "expectations": checks,
                "coverage_complete": valid_inventory
                and all(r["result"] in {"PASS", "FAIL"} for r in checks),
                "inventory_bound": bool(inventory),
            }
        )
    groups = []
    for group in plan.get("action_groups", []):
        records = [state.get("actions", {}).get(key, {}) for key in group["step_ids"]]
        complete = bool(records) and all(r.get("status") == "verified" for r in records)
        groups.append(
            {
                **group,
                "status": "COMPLETED" if complete else "INCOMPLETE",
                "limitation": "group completion is not a case verdict",
            }
        )
    return {
        "project_id": plan.get("project_id", "example"),
        "route_status": state.get("status"),
        "scheme": display_identity(state),
        "object": display_identity(state),
        "cases": cases,
        "action_groups": groups,
        "expectations": results,
        "first_failures": list(first_failures),
        "jev_block_review": state.get("block_review"),
        "jev_block_review_history": state.get("block_review_history", []),
        "confirmed_product_findings": accepted,
        "rejected_findings": rejected,
        "text_helper_model_calls": sum(
            item.get("model_calls", 0)
            for item in auxiliary_jobs
            if isinstance(item.get("model_calls", 0), int)
        ),
        "auxiliary_jobs": list(auxiliary_jobs),
        "limitation": (
            "PASS applies only to explicitly mapped deterministic expectations; "
            "no formal cases are inferred from technical smoke completion"
        ),
    }


def write_report(run_dir, first_failures=()):
    """保存本地执行报告、用例证据及已审核发现；不写正式用例 HTML。"""
    root = Path(run_dir)
    plan = json.loads((root / "plan.json").read_text())
    state = json.loads((root / "state.json").read_text())
    findings_file = root / "reviewed-findings.json"
    try:
        findings = json.loads(findings_file.read_text()) if findings_file.exists() else []
        if not isinstance(findings, list):
            raise ValueError("INVALID_FINDINGS_FILE")
    except (OSError, ValueError) as error:
        findings = []
        findings_error = type(error).__name__
    else:
        findings_error = None
    auxiliary_jobs = []
    auxiliary_receipt = root / "auxiliary-receipt.json"
    try:
        if auxiliary_receipt.exists():
            from .auxiliary_jobs import read_job_records

            receipt = json.loads(auxiliary_receipt.read_text())
            if receipt.get("root") and receipt.get("job_id"):
                auxiliary_jobs = [
                    item
                    for item in read_job_records(receipt["root"])
                    if item.get("job_id") == receipt["job_id"]
                ]
            else:
                auxiliary_jobs = [receipt]
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        auxiliary_jobs = [
            {
                "status": "unreviewed",
                "reason": "AUXILIARY_RECEIPT_UNREADABLE",
                "error_type": type(error).__name__,
                "model_calls": 0,
            }
        ]
    report = summarize(
        plan,
        state,
        str(root / "state.json"),
        first_failures=first_failures,
        findings=findings,
        auxiliary_jobs=auxiliary_jobs,
    )
    report["findings_file_error"] = findings_error
    from .case_evidence import store_case

    for case in report["cases"]:
        try:
            case["record"] = store_case(root, plan, state, case)
        except OSError as error:
            case["record_error"] = type(error).__name__
            if case["result"] == "PASS":
                case["result"] = "INCOMPLETE"
                case["evidence_storage"] = "missing"
    atomic_json(root / "expectation-results.json", report)
    if plan.get("bug_draft_directory"):
        from .bug_drafts import write_draft

        drafts = []
        for finding in report["confirmed_product_findings"]:
            try:
                drafts.append(write_draft(finding, plan["bug_draft_directory"]))
            except (OSError, ValueError, TypeError, KeyError) as error:
                drafts.append(
                    {
                        "finding": finding["id"],
                        "status": "missing",
                        "error": type(error).__name__,
                    }
                )
        # Independent output: optional image/draft failure never changes the
        # case conclusion, first failure or successful submission state.
        atomic_json(root / "bug-draft-results.json", {"drafts": drafts})
    return report
