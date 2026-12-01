"""从 Runner 已有队列和事件得到看板数据，只返回展示所需的字段。"""

import hashlib
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from dashboard_labels import VARIANTS, action_title, batch_title, human_text, products, task_title
from queue_status import alive, project_block_review, read_object, snapshot

SKIP_DIRS = {"runs", "release", "evidence", "archive", "node_modules", "__pycache__"}
JEV_REQUEST_EVENTS = {"jev_target_request", "jev_block_request"}
TIMELINE_EVENTS = JEV_REQUEST_EVENTS | {
    "jev_block_response",
    "jev_decision",
    "target_recovery_expanded",
    "block_review_waiting",
    "block_review_started",
    "block_review_finished",
    "step_verified",
    "action_armed",
    "action_receipt",
    "wait_state_changed",
    "wait_path_mismatch",
    "product_validation_block",
    "blocked",
    "completed",
    "subflow_started",
    "subflow_completed",
}
CODE = re.compile(r"(?:[A-Z][A-Z0-9_]{1,79}|[a-z]+(?:_[a-z0-9]+)+)(?=[:\s]|$)")


def reason_code(value):
    """只显示 Runner 错误码，排除异常附带的请求、路径和业务数据。"""
    if not value:
        return None
    if str(value).startswith("timed out"):
        return "TIMEOUT"
    match = CODE.match(str(value))
    return match.group() if match else "UNSTRUCTURED_REASON"


def signature(path):
    """识别原子替换，即便新旧文件大小相同。"""
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_ino, stat.st_mtime_ns, stat.st_size


@lru_cache(maxsize=128)
def jev_model_calls(path, version):
    """统计已记下的模型请求，完整读取日志以免遗漏较早的请求。"""
    if version is None:
        return None
    count = 0
    try:
        with path.open("rb") as stream:
            for line in stream:
                if b"jev_" not in line or not line.endswith(b"\n"):
                    continue
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if isinstance(event, dict) and event.get("event") in JEV_REQUEST_EVENTS:
                    count += 1
    except OSError:
        return None
    return count


@lru_cache(maxsize=128)
def step_judgments(path, version):
    """将已记录的 Jev 结论投影到步骤，省略请求正文、凭据和原始模型响应。"""
    answers = {}
    candidates = {}
    if version is None:
        return answers
    try:
        with path.open("rb") as stream:
            for line in stream:
                if b"jev_" not in line or not line.endswith(b"\n"):
                    continue
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(row, dict):
                    continue
                event = row.get("event")
                step = row.get("step")
                if event == "jev_target_request":
                    criteria = (row.get("request") or {}).get("questions", {}).get("target", {}).get("criteria", {})
                    candidates = {
                        key: human_text(item.get("label"))
                        for key, item in criteria.items() if isinstance(item, dict)
                    }
                    continue
                if not isinstance(step, str) or event not in {"jev_decision", "jev_block_response"}:
                    continue
                target = event == "jev_decision"
                raw = row.get("decision" if target else "result")
                if not isinstance(raw, dict):
                    continue
                fallback = raw.get("status") == "selected_by_order_fallback"
                if fallback:
                    raw = raw.get("jev_result") or {}
                status = raw.get("status" if target else "decision")
                if status not in {"selected", "review", "none_match", "reobserve",
                                  "insufficient_evidence", "blocked", "ready", "wait", "uncertain"}:
                    continue
                result = {"status": status, "reason": reason_code(raw.get("reason"))}
                if fallback:
                    result["ordered_fallback"] = True
                if status == "selected" and isinstance(raw.get("candidate_id"), str):
                    result["target"] = candidates.get(raw["candidate_id"])
                confidence = raw.get("confidence")
                if type(confidence) in (int, float) and 0 <= confidence <= 1:
                    result["confidence"] = round(confidence * 100)
                answers.setdefault(step, {})["target" if target else "page"] = result
    except OSError:
        return {}
    return answers


def queue_dirs(roots):
    """找到实际队列，跳过冻结包、运行目录和目录软链接。"""
    for root in roots:
        for name, dirs, files in os.walk(root):
            dirs[:] = [
                child for child in dirs
                if child not in SKIP_DIRS and not child.startswith((".", "release-"))
            ]
            if "queue.json" in files:
                parent = Path(name)
                if not (parent / "queue.json").is_symlink():
                    yield parent


def event_tail(run, limit=24):
    """读取有界事件尾部并投影到时间、步骤和结果码。"""
    path = run / "events.jsonl"
    budget = 128 * 1024
    try:
        with path.open("rb") as stream:
            start = max(0, os.fstat(stream.fileno()).st_size - budget)
            stream.seek(start)
            raw = stream.read(budget)
    except OSError:
        return []
    lines = raw.splitlines()
    if start:
        lines = lines[1:]
    if raw and not raw.endswith(b"\n"):
        lines = lines[:-1]
    events = []
    for line in reversed(lines):
        try:
            data = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(data, dict) or data.get("event") not in TIMELINE_EVENTS:
            continue
        receipt = data.get("result")
        receipt = receipt if isinstance(receipt, dict) else {}
        events.append(
            {
                "event": data["event"],
                "at": data.get("at"),
                "step": data.get("step"),
                "elapsed_ms": data.get("elapsed_ms"),
                "reason": reason_code(data.get("reason") or receipt.get("reason")),
            }
        )
        if data["event"] == "jev_decision":
            decision = data.get("decision") or {}
            events[-1]["selected"] = decision.get("status") == "selected"
        if data["event"] == "action_receipt":
            delivered = receipt.get("dispatched")
            if isinstance(delivered, bool):
                events[-1]["dispatched"] = delivered
        if data["event"] == "block_review_finished":
            events[-1]["block_review"] = project_block_review(data.get("review"))
        if len(events) >= limit:
            break
    return events


def action_dispatch(record):
    """区分已派发、明确未派发和送达未知，供卡片与详情共用。"""
    receipt = record.get("receipt") or {}
    if "dispatched" in receipt:
        return {True: "sent", False: "not_sent", None: "unknown"}.get(receipt["dispatched"])
    return {
        "armed": "unknown",
        "uncertain": "unknown",
        "dispatched": "sent",
        "reobserving": "not_sent",
    }.get(record.get("status"))


def step_info(plan, state, row, *, product):
    """把真实执行游标、步骤回执和已推进步数一起读给看板。"""
    steps = plan.get("steps", [])
    index = state.get("index")
    if type(index) is not int or index < 0:
        return {
            "step": row.get("step"),
            "step_title": action_title(product, step=row.get("step")),
            "total": len(steps) or None,
        }
    total = len(steps) or None
    current = steps[index] if total and index < total else {}
    # index 是执行游标，心跳可能仍指向前一条已完成的步骤。
    step = current.get("id") if total else row.get("step")
    record = (state.get("actions") or {}).get(step) or {}
    step_state = record.get("status")
    if not step_state and step == row.get("step"):
        step_state = row.get("step_state")
    position = {"step": index + 1, "total": total} if current and row["status"] == "running" else None
    return {
        "step": step,
        "step_title": action_title(
            product,
            current.get("action_ref"),
            step,
            current.get("op"),
            current.get("title") or current.get("label"),
        ),
        "action": current.get("action_ref"),
        "operation": current.get("op"),
        "advanced": index,
        "total": total,
        "step_state": step_state,
        "dispatch": action_dispatch(record),
        **({"step_position": position} if position else {}),
    }


def reconciled_steps(task, plan):
    """只有原计划和阻塞结果仍对应时，才将核销结论用于界面展示。"""
    proof = task.get("step_reconciliation") or {}
    result = task.get("result") or {}
    if (
        task.get("status") == "blocked"
        and plan.get("steps")
        and proof.get("plan_hash")
        and proof["plan_hash"] == result.get("plan_hash")
    ):
        return proof.get("steps") or {}
    return {}


def task_flow(product, plan, state, spec, status, *, reconciliation=None, archived=False):
    """按真实计划顺序显示每一步，记录不全时明确标记。"""
    steps = plan.get("steps") or []
    if not steps:
        actions = (spec or {}).get("actions") or []
        return {
            "source": "spec" if actions else "missing",
            "steps": [
                {
                    "title": action_title(product, item.get("action"), explicit=item.get("title"))
                    or item.get("action") or f"操作 {number}",
                    "status": "archived" if archived else "pending" if status == "ready" else "unverified",
                }
                for number, item in enumerate(actions, 1)
                if isinstance(item, dict)
            ],
        }
    index, actions = state.get("index"), state.get("actions") or {}
    if type(index) is not int:
        index = None
    output = []
    bound = {
        (case["case_id"], expectation["id"]): (case.get("title"), expectation.get("original"))
        for case in plan.get("case_requirements", [])
        for expectation in case.get("expectations", [])
    }
    checks = {}
    for expectation in plan.get("case_expectations", []):
        case, original = bound.get(
            (expectation.get("case_id"), expectation.get("id")), (None, None)
        )
        if original and original == expectation.get("original"):
            checks.setdefault(expectation.get("step_id"), []).append(
                {"case_id": expectation["case_id"], "title": case, "expected": original}
            )
    for position, item in enumerate(steps):
        recorded = (actions.get(item.get("id")) or {}).get("status")
        reconciled = (reconciliation or {}).get(item.get("id"))
        if recorded == "verified":
            progress = "completed"
        elif recorded == "skipped":
            progress = "skipped"
        elif reconciled:
            progress = reconciled["status"]
        elif archived:
            progress = "archived"
        elif position == index and status in {"running", "blocked"}:
            progress = status
        elif status == "completed" or (index is not None and position < index):
            progress = "unverified"
        else:
            progress = "pending"
        title = action_title(
            product,
            item.get("action_ref"),
            item.get("id"),
            item.get("op"),
            item.get("title") or item.get("label"),
        )
        step = {"id": item.get("id"), "title": title or f"操作 {position + 1}", "status": progress}
        if progress == "not_applicable":
            step["resolution_reason"] = human_text(reconciled["reason"])
        if progress == "running" and recorded:
            step["phase"] = recorded
        target = (item.get("target") or {}).get("name")
        if (
            isinstance(target, str)
            and 2 < len(target) <= 80
            and target != title
            and "://" not in target
        ):
            step["target"] = target
        if linked := checks.get(item.get("id")):
            step["checks"] = linked
        output.append(step)
    return {"source": "compiled", "steps": output}


def task_case_results(run, report=None):
    """只从独立用例核验结果取值。没有记录时返回空列表。"""
    if report is None:
        report = read_object(run / "expectation-results.json")
    return [
        {key: item.get(key) for key in ("case_id", "title", "result")}
        for item in report.get("cases", [])
        if isinstance(item, dict) and isinstance(item.get("case_id"), str)
    ]


def task_finding_refs(report, product):
    """只投影报告中的缺陷关联键，供同项目工作台匹配 Bug 清单。"""
    refs = []
    for finding in report.get("confirmed_product_findings") or []:
        if not isinstance(finding, dict) or not finding.get("id"):
            continue
        identity = finding.get("object") or finding.get("scheme") or {}
        origin = json.dumps([product, finding["id"], identity.get("url")]).encode()
        refs.append(hashlib.sha256(origin).hexdigest())
    return refs


def case_result_versions(path, tasks):
    """用例复核可能在结束后更新，列表应随实际报告变化。"""
    return tuple(
        signature(path / "runs" / task["id"] / "expectation-results.json")
        for task in tasks if task.get("run_status", task["status"]) in {"completed", "blocked"}
    )


def workflow_progress(tasks, current):
    """全流程分别汇总已推进步数和当前段的实际步骤位置。"""

    def advanced(task):
        count = task.get("advanced")
        total = task.get("total")
        if type(count) is int:
            return max(0, min(count, total)) if type(total) is int else max(0, count)
        return (total or 0) if task["status"] == "completed" else 0

    tasks = [task for task in tasks if task["status"] != "archived"]
    known = bool(tasks) and all(task.get("total") for task in tasks)
    advanced_steps = sum(advanced(task) for task in tasks)
    status = current["status"]
    if status == "completed" and any(
        task["status"] != "completed"
        or (task.get("total") and advanced(task) < task["total"])
        for task in tasks
    ):
        status = "incomplete"
    total = sum(task["total"] for task in tasks) if known else None
    progress = {
        "status": status,
        "total": total,
        "advanced": advanced_steps,
    }
    if status == "running" and (position := current.get("step_position")):
        if total is not None:
            before = 0
            for task in tasks:
                if task is current:
                    break
                before += task["total"]
            progress["step_position"] = {"step": before + position["step"], "total": total}
        else:
            progress["step_position"] = {**position, "segment_only": True}
    return progress


def identity_key(identity):
    """使用完整业务对象地址匹配接续，不以任务 ID、场景或名称猜测。"""
    url = identity.get("url") if isinstance(identity, dict) else None
    if not isinstance(url, str):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.path in {"", "/"}:
        return None
    return hashlib.sha256(url.encode()).hexdigest()


def workflow_chains(queues):
    """只有能核实原始创建记录的接续才合并，同名任务不会跨项目串线。"""
    creations, continuations = {}, {}
    for queue in queues:
        scope = (queue.get("workspace"), queue["project"])
        for task in queue["tasks"]:
            ref = [queue["id"], task["id"]]
            if task.get("created_object") and task.get("finished"):
                creations.setdefault((*scope, task["created_object"]), []).append((ref, task))
            if task.get("continued_object"):
                continuations.setdefault((*scope, task["continued_object"]), []).append((ref, task))

    chains = []
    for key, candidates in continuations.items():
        roots = creations.get(key, [])
        if len(roots) != 1:
            continue
        root, origin = roots[0]
        ordered = sorted(
            (
                (ref, task)
                for ref, task in candidates
                if ref != root
                and (
                    task.get("started")
                    and task["started"] >= origin["finished"]
                    or task["status"] == "ready"
                )
            ),
            key=lambda item: (
                item[1].get("started") is None,
                item[1].get("started") or "",
                item[0],
            ),
        )
        if ordered:
            active = [(ref, task) for ref, task in ordered if task["status"] != "archived"]
            latest = next(
                (ref for ref, task in reversed(active) if task["status"] == "running"),
                active[-1][0] if active else root,
            )
            chains.append(
                {"root": root, "current": latest, "segments": [root, *[ref for ref, _ in ordered]]}
            )
    return chains


def current_attempt(state):
    """重新领取后到新子进程启动前，忽略上一轮残留的 PID 与心跳。"""
    tasks = state.get("tasks")
    if not isinstance(tasks, dict):
        return state
    current = dict(tasks)
    for task_id, task in tasks.items():
        if not isinstance(task, dict) or task.get("status") != "running":
            continue
        claimed = task.get("claimed_at")
        started = task.get("child_started_epoch")
        if not claimed or not isinstance(started, (int, float)):
            continue
        try:
            claimed_epoch = datetime.fromisoformat(claimed).timestamp()
        except (ValueError, TypeError):
            continue
        if started < claimed_epoch:
            current[task_id] = {**task, "child_pid": None, "child_started_epoch": None}
    return {**state, "tasks": current}


def batch_activity(tasks, modified, name):
    """按最近的实际执行确定批次日期；尚待执行的计划沿用队列记录时间。"""
    times = []
    for task in tasks:
        for field in ("started", "finished"):
            value = task.get(field)
            if value:
                try:
                    times.append(datetime.fromisoformat(value).timestamp())
                except (TypeError, ValueError):
                    pass
    pending = any(task["status"] == "ready" for task in tasks)
    if not times and tasks and not pending:
        # 旧归档可能仅剩目录日期。复制归档不应把已经结束的任务变为今日执行。
        dates = re.findall(r"(?<!\d)20\d{6}(?!\d)", name)
        if dates:
            try:
                day = datetime.strptime(dates[-1], "%Y%m%d").replace(tzinfo=timezone(timedelta(hours=8)))
                if not modified or not day.timestamp() <= modified < day.timestamp() + 86400:
                    return day.timestamp()
            except ValueError:
                pass
    if modified and (not times or pending):
        times.append(modified)
    return max(times, default=None)


class DashboardData:
    """缓存历史队列的快照，执行中的队列每次采样心跳和当前步骤。"""

    def __init__(self, roots, *, discovery_interval=12):
        self.roots = tuple(Path(root).resolve() for root in roots)
        self.queues = {}
        self.cache = {}
        self.next_discovery = 0
        self.discovery_interval = discovery_interval

    def discover(self):
        """定期发现新队列，轮询之间复用已知目录。"""
        if time.monotonic() < self.next_discovery:
            return
        self.queues = {
            hashlib.sha256(os.fsencode(path)).hexdigest()[:24]: path
            for path in queue_dirs(self.roots)
        }
        self.cache = {key: item for key, item in self.cache.items() if key in self.queues}
        self.next_discovery = time.monotonic() + self.discovery_interval

    def queue(self, key):
        """关联队列摘要与任务详情，保留子流程、首次失败以及标签页槽位。"""
        path = self.queues[key]
        stamp = signature(path / "queue.json")
        cached = self.cache.get(key)
        if (
            cached and stamp == cached[0] and not cached[1]
            and case_result_versions(path, cached[2]["tasks"]) == cached[3]
        ):
            return cached[2]
        state = current_attempt(read_object(path / "queue.json"))
        try:
            status = snapshot(path, queue=state)
        except (KeyError, ValueError, TypeError, AttributeError):
            status = {"status": "QUEUE_SCHEMA_ERROR"}
        tasks = state.get("tasks", {})
        product = state.get("project_id", "example")
        parallel = state.get("parallel") or {}
        targets = parallel.get("target_ids", [])
        raw_blockers = state.get("blocking_items") or [state.get("blocking_item")]
        blockers = [task_id for task_id in raw_blockers if task_id]
        seen = []
        for ordinal, row in enumerate(status.get("tasks", []), 1):
            task_id = row["id"]
            task = tasks.get(task_id, {})
            run = Path(row["run_dir"])
            plan = read_object(run / "plan.json")
            run_state = read_object(run / "state.json")
            title, description = task_title(product, task, plan, ordinal)
            run_status = row["status"]
            failure = task.get("first_failure") or {}
            result = task.get("result") or {}
            reconciled = bool(reconciled_steps(task, plan))
            archive = task.get("attempt_archive")
            task_status = "archived" if archive else "completed" if reconciled else run_status
            target = row.get("target_id")
            lane = targets.index(target) + 1 if target in targets else None
            waiting_for = [
                dependency
                for dependency in task.get("dependencies", [])
                if tasks.get(dependency, {}).get("status") != "completed"
            ]
            reason = (
                reason_code(row.get("reason") or result.get("reason"))
                if run_status == "blocked"
                else None
            )
            if reason == "PAGE_ERROR" and str(row.get("reason") or result.get("reason")).split(": ", 1)[-1] == "AUTH_REQUIRED":
                reason = "AUTH_REQUIRED"
            started = task.get("claimed_at")
            finished = task.get("finished_at")
            spec = task.get("spec") or {}
            entry = identity_key(plan.get("initial_identity") or spec.get("initial_identity"))
            observed = identity_key(row.get("object"))
            created = None
            if observed and not entry:
                create_steps = [
                    step["id"]
                    for step in plan.get("steps", [])
                    if step.get("after") == "created" and step.get("id")
                ]
                if create_steps:
                    records = run_state.get("actions", {})
                    if any(
                        records.get(step, {}).get("status") == "verified" for step in create_steps
                    ):
                        created = observed
            if task_status not in {"blocked", "completed", "archived"} or (
                started and finished and finished < started
            ):
                finished = None
            report = (
                read_object(run / "expectation-results.json")
                if run_status in {"completed", "blocked", "running"} else {}
            )
            seen.append(
                {
                    "id": task_id,
                    "title": title,
                    "object_name": (row.get("object") or {}).get("name") or (row.get("object") or {}).get("title"),
                    "created_object": created,
                    "continued_object": entry if not observed or observed == entry else None,
                    "variant": VARIANTS.get(task_id.lower()) if len(tasks) > 1 else None,
                    "description": description,
                    "status": task_status,
                    **({"operator_pause": True} if task.get("operator_pause") else {}),
                    **({"run_status": run_status, "reconciled": True} if reconciled else {}),
                    **({"run_status": run_status, "archive_reason": human_text(archive["reason"])}
                       if archive else {}),
                    "attention": row.get("attention"),
                    "reason": reason,
                    "block_review": row.get("block_review"),
                    "block_resolution": row.get("block_resolution"),
                    "first_failure": reason_code(
                        failure.get("reason") or row.get("previous_failure")
                    ),
                    "lane": lane if targets else 1 if task_status == "running" else None,
                    "target_id": target,
                    "pid": task.get("child_pid") if task_status == "running" else None,
                    "started": started if task_status != "ready" else None,
                    "finished": finished,
                    "waiting_for": waiting_for,
                    "blocked_by": blockers if task_status == "ready" else [],
                    "block_scope": task.get("block_scope") if task_status == "blocked" else None,
                    "subflow": row.get("subflow"),
                    "step_state": row.get("step_state"),
                    "case_results": task_case_results(run, report)
                    if run_status in {"completed", "blocked"} else [],
                    "finding_refs": task_finding_refs(report, product),
                    **step_info(plan, run_state, row, product=product),
                }
            )
            if reconciled:
                seen[-1]["advanced"] = len(plan["steps"])
            if task_status == "running" and not task.get("child_pid"):
                if alive(task.get("owner")) is False:
                    seen[-1]["attention"] = "QUEUE_OWNER_EXITED"
        reviews = status.get("reviews") or {}
        # 审核进度可以独立更新，附有审核的队列不能只按 queue.json 缓存。
        live = bool(reviews) or any(task["status"] == "running" for task in seen)
        root = next(root for root in self.roots if path.is_relative_to(root))
        relative = path.relative_to(root)
        name = relative.as_posix() if relative.parts else path.name
        modified = stamp[1] / 1e9 if stamp else None
        activity = batch_activity(seen, modified, name)
        batch_status = status["status"]
        closed = (
            any(task.get("reconciled") or task["status"] == "archived" for task in seen)
            and all(task["status"] in {"completed", "archived"} for task in seen)
            and not reviews.get("attention")
        )
        if closed:
            if reviews.get("pending"):
                batch_status = "REVIEW_PENDING"
            elif all(task["status"] == "archived" for task in seen):
                batch_status = "ARCHIVED"
            else:
                batch_status = "COMPLETED" if state.get("sealed") else "DRAINED"
        data = {
            "id": key,
            "name": name,
            "title": batch_title(
                name, state.get("display_name") or state.get("title"), seen, activity
            ),
            "project": product,
            "status": batch_status,
            "modified": modified,
            "activity": activity,
            "lanes": len(targets) or 1,
            "tasks": seen,
            "reviews": [
                {
                    "id": job["job_id"],
                    "status": job["status"],
                    "reason": reason_code(job["reason"]),
                }
                for job in reviews.get("jobs", [])
            ],
        }
        self.cache[key] = stamp, live, data, case_result_versions(path, seen)
        return data

    def overview(self):
        """按最近变化返回已发现队列，包括空队列和读取出错的队列。"""
        self.discover()
        return {
            "products": [{"id": key, "name": value} for key, value in products().items()],
            "queues": sorted(
                (self.queue(key) for key in self.queues),
                key=lambda queue: queue["activity"] or queue["modified"] or 0,
                reverse=True,
            ),
        }

    def detail(self, key, task_id):
        """仅允许读取看板中已登记的任务，聚合派发状态、心跳和最近事件。"""
        self.discover()
        if key not in self.queues:
            return None
        queue = self.queue(key)
        task = next((row for row in queue["tasks"] if row["id"] == task_id), None)
        if task is None:
            return None
        run = self.queues[key] / "runs" / task_id
        state = read_object(run / "state.json")
        heartbeat = read_object(run / "execution-heartbeat.json")
        plan = read_object(run / "plan.json")
        queue_record = read_object(self.queues[key] / "queue.json")
        record_task = queue_record.get("tasks", {}).get(task_id, {})
        spec = record_task.get("spec")
        progress = step_info(plan, state, task, product=queue["project"])
        by_step = {step["id"]: step for step in plan.get("steps", []) if "id" in step}
        record = state.get("actions", {}).get(progress.get("step"), {})
        current_heartbeat = (
            task["status"] == "running" and task["pid"] and heartbeat.get("pid") == task["pid"]
        )
        diagnostic = heartbeat.get("diagnostic") if current_heartbeat else None
        events = event_tail(run)
        journal = run / "events.jsonl"
        journal_version = signature(journal)
        reconciliation = reconciled_steps(record_task, plan)
        flow_status = task.get("run_status", task["status"])
        if flow_status == "blocked" and (record_task.get("result") or {}).get("dispatch_preflight"):
            flow_status = "ready"
        flow = task_flow(
            queue["project"], plan, state, spec, flow_status,
            reconciliation=reconciliation,
            archived=task["status"] == "archived",
        )
        judgments = step_judgments(journal, journal_version)
        for step in flow["steps"]:
            if known := judgments.get(step.get("id")):
                step["jev"] = known
        for event in events:
            step = by_step.get(event.get("step"), {})
            event["step_title"] = action_title(
                queue["project"],
                step.get("action_ref"),
                event.get("step"),
                step.get("op"),
                step.get("title") or step.get("label"),
            )
        return {
            **task,
            **progress,
            **({"advanced": task["advanced"]} if reconciliation else {}),
            "flow": flow,
            "heartbeat": heartbeat.get("at") if current_heartbeat else None,
            "page_unchanged_s": (
                heartbeat.get("last_page_change_age_s") if current_heartbeat else None
            ),
            "wait_reason": (
                reason_code(diagnostic.get("reason")) if isinstance(diagnostic, dict) else None
            ),
            "dispatch": action_dispatch(record),
            "step_state": record.get("status"),
            "step_elapsed": record.get("elapsed"),
            "events": events,
            "jev_model_calls": jev_model_calls(journal, journal_version),
        }
