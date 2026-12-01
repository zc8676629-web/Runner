"""汇总已关联批次的逐例证据，预览并回填本项目用例。"""

import hashlib
import json
from datetime import datetime

from queue_status import read_object

from . import documents
from .casebooks import inline_scripts
from .store import WorkspaceError

OUTCOMES = ("PASS", "FAIL", "BLOCKED", "INCOMPLETE", "NOT_TESTED")


def _lines(values):
    if isinstance(values, str):
        values = [values]
    return [line.strip() for value in values for line in value.splitlines() if line.strip()]


def test_set_links(store, project, *, content=None):
    """从已入队路线的覆盖说明恢复关联，核对正式用例编号和原预期。"""
    with store.connection() as db:
        routes = db.execute(
            "SELECT r.task_id,r.batch,r.prepared FROM test_set_runs r "
            "JOIN test_set t ON t.id=r.test_id WHERE t.project=? AND r.state='queued'",
            (project,),
        ).fetchall()
        if not routes:
            return {}
        if content is None:
            content = documents.current(store, project, "cases", db)["content"]
    if not content:
        return {}
    aliases = {}
    for case in json.loads(inline_scripts(content)["workbench-data"])["cases"]:
        for code in {case.get("id"), case.get("code")} - {None, ""}:
            aliases.setdefault(code, []).append(case)
    links = {}
    for route in routes:
        prepared = json.loads(route["prepared"])
        design = prepared.get("design", {})
        reviews = prepared.get("case_reviews", {})
        for line in design.get("expected", []):
            code, _, description = line.partition("｜")
            coverage, separator, original = description.partition("。用例原预期：")
            matches = aliases.get(code.strip(), [])
            if not separator or not coverage.strip() or len(matches) != 1:
                continue
            case = matches[0]
            expected = "；".join(_lines(case.get("expected") or []))
            if not expected or expected != original.strip():
                continue
            case_link = case.get("id") or case.get("code")
            review = reviews.get(case_link, {})
            reviewed = (
                review.get("expected") == expected
                and review.get("result") in {"PASS", "FAIL"}
                and review.get("evidence")
            )
            links.setdefault((route["batch"], route["task_id"]), {})[case_link] = {
                "case_id": case_link,
                "case_code": case.get("code") or case_link,
                "case_link": case_link,
                "title": case.get("title", ""),
                "result": review["result"] if reviewed else "INCOMPLETE",
                "coverage": coverage,
                **({"review_note": review["note"]} if reviewed else {}),
            }
    return {key: list(cases.values()) for key, cases in links.items()}


def _runs(path, batch):
    for task in batch["tasks"]:
        status = task.get("run_status", task["status"])
        if status not in {"completed", "blocked"}:
            continue
        run = path / "runs" / task["id"]
        plan = read_object(run / "plan.json")
        if plan.get("project_id") != batch["project"]:
            continue
        report_path = run / "expectation-results.json"
        report = read_object(report_path)
        if report.get("project_id") != batch["project"]:
            report = {}
        if report and task.get("started"):
            try:
                if (
                    report_path.stat().st_mtime
                    < datetime.fromisoformat(task["started"]).timestamp()
                ):
                    report = {}
            except (ValueError, OSError):
                report = {}
        yield task, plan, report


def _outcome(record, bound, status):
    checks = record.get("expectations", [])
    mapped = {check["id"]: check.get("original") for check in checks} == {
        check["id"]: check["original"] for check in bound["expectations"]
    }
    verdicts = {check.get("result") for check in checks}
    if record.get("inventory_bound") is True and mapped:
        if record.get("result") == "FAIL" and "FAIL" in verdicts:
            return "FAIL"
        if (
            record.get("result") == "PASS"
            and record.get("coverage_complete") is True
            and verdicts == {"PASS"}
        ):
            return "PASS"
    if "BLOCKED" in verdicts or (not record and status == "blocked"):
        return "BLOCKED"
    return "INCOMPLETE"


def summarize(store, project, batch, path):
    """只认当前正式用例原文对应的结果，重复用例按本批最严重的实测结果汇总。"""
    item = documents.current(store, project, "cases")
    if not item["content"]:
        raise WorkspaceError("请先为当前项目关联测试用例", 409)
    book = json.loads(inline_scripts(item["content"])["workbench-data"])
    rows = {}
    aliases = {}
    for case in book["cases"]:
        key = case.get("id") or case.get("code")
        if not key:
            continue
        rows[key] = {
            "id": key,
            "code": case.get("code") or key,
            "title": case.get("title", ""),
            "current": case.get("result") or "",
            "outcome": "NOT_TESTED",
            "source": None,
        }
        for alias in {key, case.get("code")} - {None, ""}:
            aliases.setdefault(alias, []).append(case)

    ranked = {"NOT_TESTED": 0, "INCOMPLETE": 1, "BLOCKED": 2, "PASS": 3, "FAIL": 4}
    excluded = set()
    links = test_set_links(store, project, content=item["content"])
    for task, plan, report in _runs(path, batch):
        for case in links.get((str(path), task["id"]), []):
            row = rows[case["case_link"]]
            outcome = case["result"]
            if ranked[outcome] > ranked[row["outcome"]]:
                row.update(outcome=outcome, source=task["id"])
        reported = {case["case_id"]: case for case in report.get("cases", [])}
        for bound in plan.get("case_requirements", []):
            case_id = bound["case_id"]
            matches = aliases.get(case_id, [])
            if len(matches) != 1:
                excluded.add(case_id)
                continue
            case = matches[0]
            row = rows[case.get("id") or case["code"]]
            expected = _lines(case.get("expected") or [])
            originals = [check["original"] for check in bound.get("expectations", [])]
            if (
                not expected
                or row["title"].strip() != bound["title"].strip()
                or expected != _lines(originals)
            ):
                excluded.add(case_id)
                continue
            outcome = _outcome(
                reported.get(case_id, {}), bound, task.get("run_status", task["status"])
            )
            if ranked[outcome] > ranked[row["outcome"]]:
                row.update(outcome=outcome, source=task["id"])

    values = list(rows.values())
    counts = {key: sum(row["outcome"] == key for row in values) for key in OUTCOMES}
    snapshot = json.dumps(
        [item["revision"], batch["id"], values], ensure_ascii=False, sort_keys=True
    )
    return {
        "batch": batch["id"],
        "title": batch["title"],
        "base": item["revision"],
        "snapshot": hashlib.sha256(snapshot.encode()).hexdigest(),
        "counts": counts,
        "excluded": len(excluded),
        "rows": values,
    }


def apply(store, project, preview, payload):
    """仅保存手动勾选的通过或未通过结果，保留用例文本及人工备注。"""
    if payload.get("snapshot") != preview["snapshot"]:
        raise WorkspaceError("用例或执行结果已变化，请重新读取预览", 409)
    ids = payload.get("cases")
    if not isinstance(ids, list) or not ids or any(not isinstance(key, str) for key in ids):
        raise WorkspaceError("请选择需要回填的用例")
    choices = {
        row["id"]: row["outcome"].lower()
        for row in preview["rows"]
        if row["outcome"] in {"PASS", "FAIL"} and row["current"] != row["outcome"].lower()
    }
    if not set(ids) <= choices.keys():
        raise WorkspaceError("所选用例的结果已变化，请重新读取预览", 409)
    item = documents.current(store, project, "cases")
    if item["revision"] != preview["base"]:
        raise WorkspaceError("项目用例已更新，请重新读取预览", 409)
    book = json.loads(inline_scripts(item["content"])["workbench-data"])
    chosen = set(ids)
    for case in book["cases"]:
        key = case.get("id") or case.get("code")
        if key in chosen:
            case["result"] = choices[key]
    book["revision"] = book.get("revision", 0) + 1
    return {**documents.edit_cases(store, project, preview["base"], book), "updated": len(chosen)}
