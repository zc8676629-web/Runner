"""只读汇总任务与阻塞，并等待有意义的变化；普通心跳不会唤醒模型。

供 Agent 宿主用一个长等待进程接收事件，不注册定时任务、不连接浏览器。
监控只读现有队列；恢复或修改任务仍调用 TaskQueue 的事务接口。
"""

import argparse
import hashlib
import json
import os
import time
from collections import OrderedDict
from datetime import datetime
from pathlib import Path


def read_object(path):
    """原子发布文件可直接读取；缺失与损坏分别返回，绝不假造空队列。"""
    try:
        value = json.loads(Path(path).read_text())
        return value if isinstance(value, dict) else {"read_error": "INVALID_OBJECT"}
    except FileNotFoundError:
        return {"read_error": "NOT_FOUND"}
    except (OSError, ValueError):
        return {"read_error": "UNREADABLE_OR_PARTIAL"}


def alive(pid):
    """只检查本机进程是否存在，不发送控制信号。"""
    if type(pid) is not int or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


# 只缓存有限运行目录；文件未变时不重复读，普通心跳不能覆盖最后一次真实子步骤。
_SUBFLOW_CACHE = OrderedDict()
_SUBFLOW_TAIL_BYTES = 65536
_SUBFLOW_EVENTS = {
    "step_verified",
    "action_receipt",
    "action_armed",
    "blocked",
    "completed",
    "subflow_started",
    "subflow_completed",
    "failed",
}


def subflow_progress(path):
    """读取固定上限的事件尾部，仅提取跨产品通用的实际子流程步骤。"""
    path = Path(path)
    key = str(path)
    try:
        stat = path.stat()
        version = (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        cached = _SUBFLOW_CACHE.get(key)
        if cached and cached["version"] == version:
            _SUBFLOW_CACHE.move_to_end(key)
            return cached["progress"]
        same_file = (
            cached and cached["version"][0] == stat.st_ino and cached["version"][1] <= stat.st_size
        )
        progress = cached["progress"] if same_file else None
        start = max(0, stat.st_size - _SUBFLOW_TAIL_BYTES)
        with path.open("rb") as stream:
            stream.seek(start)
            raw = stream.read(_SUBFLOW_TAIL_BYTES)
        lines = raw.splitlines()
        if start and lines:
            lines.pop(0)  # 有界尾部可能从长JSON行中间开始。
        if raw and not raw.endswith(b"\n") and lines:
            lines.pop()  # 生产者仍在写的最后一行留待下一次完整读取。
        for line in lines:
            try:
                item = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(item, dict) or item.get("event") not in _SUBFLOW_EVENTS:
                continue
            flow = item.get("subflow")
            flow_data = flow if isinstance(flow, dict) else {}
            kind = (
                flow if isinstance(flow, str) else flow_data.get("type", item.get("subflow_type"))
            )
            ident = item.get("subflow_id", flow_data.get("id", item.get("scene_id")))
            if not kind and not ident:
                continue
            if kind is not None and not isinstance(kind, str):
                continue
            if ident is not None and not isinstance(ident, (str, int)):
                continue
            progress = {
                "type": kind or "subflow",
                "id": ident,
                "step": item.get("step", flow_data.get("step")),
                "event": item["event"],
                "at": item.get("at"),
            }
            round_value = item.get("round", flow_data.get("round", item.get("round_index")))
            if isinstance(round_value, (str, int)):
                progress["round"] = round_value
        _SUBFLOW_CACHE[key] = {"version": version, "progress": progress}
        _SUBFLOW_CACHE.move_to_end(key)
        while len(_SUBFLOW_CACHE) > 128:
            _SUBFLOW_CACHE.popitem(last=False)
        return progress
    except OSError:
        _SUBFLOW_CACHE.pop(key, None)
        return None


def project_block_review(review):
    """只公开复核状态与结论，模型参数和现场仍留在证据中。"""
    if not isinstance(review, dict):
        return None
    state, decision = review.get("state"), review.get("decision")
    if state not in ("awaiting_jev", "judged", "mechanical"):
        return None
    projected = {"state": state}
    if decision in ("blocked", "ready", "wait", "uncertain"):
        projected["decision"] = decision
    return projected


def task_block_resolution(task):
    """公开保留阻塞的处置与时间。记录没有复核人，也不代表步骤已完成。"""
    resolutions = task.get("resolutions") or []
    if not resolutions:
        return None
    latest = resolutions[-1]
    if latest.get("decision") != "leave_blocked" or not latest.get("evidence"):
        return None
    at = latest.get("at")
    finished = task.get("finished_at")
    try:
        recorded = datetime.fromisoformat(at)
        if finished and recorded < datetime.fromisoformat(finished):
            return None
    except (TypeError, ValueError):
        return None
    return {"decision": "leave_blocked", "at": at}


def task_block_review(task, run, state, result):
    """终态保留原暂停判定，执行中只显示本次 Jev 复核。"""
    if task.get("status") == "blocked":
        review = project_block_review(result.get("block_review"))
        if review:
            return review
        if result.get("preflight_blocked") is True:
            return {"state": "mechanical"}
        return {"state": "historical"}
    if task.get("status") == state.get("status") == "running":
        review = project_block_review(state.get("block_review"))
        if review and review["state"] == "awaiting_jev" and task.get("child_started_epoch"):
            try:
                if (run / "state.json").stat().st_mtime >= task["child_started_epoch"]:
                    return review
            except OSError:
                pass
    return None


def snapshot(root, *, now=None, queue=None):
    """提取任务身份、当前步骤和首次异常；不输出完整计划、输入或认证文件。"""
    root = Path(root).resolve()
    if queue is None:
        queue = read_object(root / "queue.json")
    if queue.get("read_error"):
        return {"status": "QUEUE_" + queue["read_error"], "queue": str(root)}
    tasks = queue.get("tasks")
    if not isinstance(tasks, dict):
        return {"status": "QUEUE_SCHEMA_ERROR", "queue": str(root)}
    rows = []
    for task_id, task in tasks.items():
        if not isinstance(task, dict) or not isinstance(task_id, str):
            return {"status": "QUEUE_SCHEMA_ERROR", "queue": str(root)}
        run = root / "runs" / task_id
        # 监控不接受任务ID作为路径跳转；正式ID还由队列契约检查。
        if run.resolve().parent != (root / "runs").resolve():
            return {"status": "QUEUE_UNSAFE_TASK_ID", "queue": str(root)}
        state = read_object(run / "state.json")
        heartbeat = read_object(run / "execution-heartbeat.json")
        result = read_object(run / "result.json")
        row = {"id": task_id, "status": task.get("status"), "run_dir": str(run)}
        if task.get("browser_assignment"):
            row["target_id"] = task["browser_assignment"]["target_id"]
        identity = state.get("identity")
        if isinstance(identity, dict):
            row["object"] = {
                key: identity[key]
                for key in ("name", "title", "platform", "mode", "url", "id", "scheme_id")
                if key in identity
            }
        row["step_index"] = state.get("index")
        row["step"] = heartbeat.get("step")
        if heartbeat.get("step_state") is not None:
            row["step_state"] = heartbeat["step_state"]
        progress = subflow_progress(run / "events.jsonl")
        if progress:
            row["subflow"] = progress
        # 恢复后仍保留首次result作为证据，但旧失败不能冒充当前运行的阻塞原因。
        row["reason"] = state.get("reason")
        if task.get("status") == "blocked":
            accepted_result = task.get("result") or result
            failures = task.get("failures") or []
            if task.get("liveness") in {"orphaned_active", "abandoned"} and failures:
                latest_result = failures[-1].get("result") or {}
                if str(latest_result.get("reason", "")).startswith("RUNNER_INTERRUPTED:"):
                    accepted_result = latest_result
            row["reason"] = accepted_result.get("reason") or row["reason"]
            row["block_review"] = task_block_review(task, run, state, accepted_result)
            if resolution := task_block_resolution(task):
                row["block_resolution"] = resolution
        elif result.get("status") == "blocked" and result.get("reason"):
            row["previous_failure"] = result["reason"]
        row["process_alive"] = alive(task.get("child_pid"))
        if task.get("status") == "running":
            if review := task_block_review(task, run, state, result):
                row["block_review"] = review
            pid = task.get("child_pid")
            if pid and row["process_alive"] is False:
                row["attention"] = "CHILD_EXITED"
            elif heartbeat.get("pid") == pid and not heartbeat.get("read_error"):
                try:
                    modified_at = (run / "execution-heartbeat.json").stat().st_mtime
                except OSError:
                    # 心跳可在读取与stat之间被清理；不能让监控因此退出而漏掉阻塞。
                    row["attention"] = "HEARTBEAT_UNAVAILABLE"
                else:
                    age = max(0, (time.time() if now is None else now) - modified_at)
                    if age > queue.get("child_heartbeat_timeout_s", 120):
                        row["attention"] = "HEARTBEAT_STALE"
            elif task.get("child_started_epoch"):
                age = (time.time() if now is None else now) - task["child_started_epoch"]
                if age > queue.get("child_heartbeat_timeout_s", 120):
                    row["attention"] = "HEARTBEAT_MISSING"
        rows.append(row)
    blocked = any(row.get("attention") or row["status"] == "blocked" for row in rows)
    completed = bool(rows) and all(row["status"] == "completed" for row in rows)
    review = None
    if queue.get("reviews"):
        review_state = read_object(Path(queue["reviews"]["root"]) / "review-queue.json")
        jobs = review_state.get("jobs", {})
        review = {
            "root": queue["reviews"]["root"],
            "outbox": queue.get("review_outbox", {}),
            "jobs": [
                {
                    "job_id": job["job_id"],
                    "status": job["status"],
                    "outcome": job.get("outcome"),
                    "reason": job.get("reason"),
                }
                for job in jobs.values()
            ],
        }
        review["pending"] = any(
            j["status"] in {"ready", "leased", "attention"} for j in review["jobs"]
        ) or any(item.get("status") != "enqueued" for item in review["outbox"].values())
        review["attention"] = any(
            j["status"] in {"attention", "cancelled"} for j in review["jobs"]
        ) or any(item.get("status") == "attention" for item in review["outbox"].values())
        blocked = blocked or review["attention"]
    return {
        "status": "NEEDS_ATTENTION"
        if blocked
        else "REVIEW_PENDING"
        if completed and review and review["pending"]
        else "COMPLETED"
        if completed and queue.get("sealed", False)
        else "DRAINED"
        if completed
        else "ACTIVE"
        if rows
        else "EMPTY",
        "queue": str(root),
        "sealed": queue.get("sealed", False),
        "blocking_item": queue.get("blocking_item"),
        "blocking_items": queue.get("blocking_items", []),
        "parallel": queue.get("parallel"),
        "reviews": review,
        "tasks": rows,
        "model_calls": 0,
        "browser_connections": 0,
    }


def event_key(value):
    """排除每秒变化的时间戳，只有步骤/状态/阻塞等变化才结束等待。"""
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def wait_for_change(root, *, after=None, timeout=3600, interval=0.25):
    """保持单个程序等待；返回一次事件或到期，不自行调用模型或重新启动。"""
    start = time.monotonic()
    initial = snapshot(root)
    baseline = after or event_key(initial)
    while True:
        value = snapshot(root)
        key = event_key(value)
        if key != baseline or value["status"] in {"NEEDS_ATTENTION", "COMPLETED"}:
            return {**value, "event": "STATE_CHANGED", "cursor": key}
        if time.monotonic() - start >= timeout:
            return {**value, "event": "WAIT_EXPIRED", "cursor": key}
        time.sleep(min(interval, max(0, timeout - (time.monotonic() - start))))


def main(argv=None, *, watch=False):
    """统一入口转发；cursor可供下一次等待接续，不需把历史状态读回会话。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queue", required=True, type=Path)
    parser.add_argument("--after")
    parser.add_argument("--timeout", type=float, default=3600)
    args = parser.parse_args(argv)
    if not 0 <= args.timeout <= 43200:
        parser.error("等待范围为0至43200秒")
    value = (
        wait_for_change(args.queue, after=args.after, timeout=args.timeout)
        if watch
        else snapshot(args.queue)
    )
    if "cursor" not in value:
        value["cursor"] = event_key(value)
    print(json.dumps(value, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
