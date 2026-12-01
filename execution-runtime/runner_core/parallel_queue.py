"""在同一队列、同一浏览器连接上向最多三个空闲标签派发任务。

只负责领取、租约与子进程编排；编译、授权、执行、心跳和断点仍复用 TaskQueue。
任务全程拥有同一标签，已派发结果未知时保留占用，不转移或重放。
"""

import copy
import json
import os
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from .browser import WorkerPoolSession
from .engine import Blocked, atomic_json
from .queue_integrity import diagnose
from .queue_snapshot import QueueSnapshot
from .task_binding import SCOPE_FIELDS


def task_scope(binding):
    """提取worker需要的不可变租约四元组，不传计划、授权或输入。"""
    return {key: binding[key] for key in SCOPE_FIELDS}


def verify_parallel_releases(state):
    """拒绝把并行任务交给尚不支持scope和分层执行锁的旧冻结版本。"""
    import json

    checked = set()
    for task in state["tasks"].values():
        if task["status"] not in {"ready", "running"} or task["release"] in checked:
            continue
        release = Path(task["release"])
        files = json.loads((release / "manifest.json").read_text())["files"]
        if not {"task-tab-pool.mjs", "runner_core/task_binding.py"}.issubset(files):
            raise Blocked("PARALLEL_RUNTIME_UPGRADE_REQUIRED")
        checked.add(task["release"])


def _release_completed(queue, pool, config, released, retry_after):
    """完成状态先落盘再归还槽位；重启后补发丢失的释放回执。"""
    with queue.locked() as state:
        tasks = copy.deepcopy(list(state["tasks"].values()))
    pending = False
    for task in tasks:
        binding = task.get("browser_assignment")
        if (
            task["status"] != "completed"
            or not binding
            or binding["pool_id"] != config["pool_id"]
            or binding["lease_id"] in released
            or task.get("browser_release", {}).get("lease_id") == binding["lease_id"]
        ):
            continue
        lease_id = binding["lease_id"]
        if time.monotonic() < retry_after.get(lease_id, 0):
            pending = True
            continue
        receipt = pool.release_task(task_scope(binding), completed=True)
        if not receipt.get("released"):
            if receipt.get("reason") != "task_release_not_safe":
                raise Blocked("QUEUE_INVALID_RELEASE_RECEIPT")
            retry_after[lease_id] = time.monotonic() + 1
            pending = True
            continue
        released.add(binding["lease_id"])
        with queue.locked() as current:
            current["tasks"][task["id"]]["browser_release"] = {
                "lease_id": binding["lease_id"],
                "receipt": receipt,
            }
    return pending


def _stop_owned_children(queue, active):
    """只向本队列已经派发的运行目录发送协作停止，不杀浏览器或其他队列。"""
    for task in active.values():
        out = queue.root / "runs" / task["id"]
        out.mkdir(parents=True, exist_ok=True)
        (out / "STOP").touch()


def _readiness_timeout(error):
    """只把可选就绪读取的明确超时视为可退避，权限和协议错误不降级。"""
    if isinstance(error, TimeoutError):
        return True
    diagnostic = getattr(error, "diagnostic", {})
    excerpt = diagnostic.get("body_excerpt", "")
    try:
        body = json.loads(excerpt)
    except (ValueError, TypeError):
        body = None
    if isinstance(body, dict) and body.get("reason") == "CDP_COMMAND_TIMEOUT":
        return True
    return diagnostic.get("http_status") is None and excerpt in {"timed out", '"timed out"'}


def _record_probe_timeout(queue, error, count):
    """保留首次只读探测失败及有限续发历史，不把它提升为运行任务失败。"""
    path = queue.root / "readiness-probe-diagnostic.json"
    previous = json.loads(path.read_text()) if path.exists() else {}
    event = {
        "kind": "optional_readiness_timeout",
        "count": count,
        "error_type": type(error).__name__,
        "at_monotonic": time.monotonic(),
        "diagnostic": getattr(error, "diagnostic", {}),
    }
    atomic_json(
        path,
        {
            "first": previous.get("first", event),
            "latest": event,
            "history": [*previous.get("history", []), event][-32:],
        },
    )


def _entry_tab_urls(pool, targets):
    """通过同一 worker 的既有状态接口读取已登记标签的地址。"""
    status = pool._request("status", {})
    if status.get("status") != "connected":
        return {}
    return {
        page["target_id"]: page["url"]
        for page in status.get("pages", [])
        if page.get("target_id") in targets and isinstance(page.get("url"), str)
    }


def _finish_interrupted(queue, active, error):
    """异常退出前保存每个自有任务，未知送达保留为reconcile而非遗留running。"""
    _stop_owned_children(queue, active)
    pending = []
    for future, task in list(active.items()):
        if future.done():
            try:
                result = future.result()
            except Exception as child_error:
                result = {
                    "status": "blocked",
                    "block_review": {"state": "mechanical"},
                    "reason": "QUEUE_CHILD_EXCEPTION:" + type(child_error).__name__,
                }
        else:
            pending.append((future, task))
            result = {
                "status": "blocked",
                "block_review": {"state": "mechanical"},
                "reason": "QUEUE_SCHEDULER_INTERRUPTED_RECONCILE",
                "liveness": "orphaned_active",
                "scheduler_error_type": type(error).__name__,
            }
        with queue.locked() as state:
            running = state["tasks"][task["id"]]["status"] == "running"
        if running:
            queue.finish(task["id"], result)
    # finish写下全局阻塞后，原wait_child会协作停止并有界返回；不杀浏览器或重放动作。
    for future, task in pending:
        try:
            observed = future.result()
        except Exception as child_error:
            observed = {
                "status": "blocked",
                "block_review": {"state": "mechanical"},
                "reason": "QUEUE_CHILD_EXCEPTION:" + type(child_error).__name__,
            }
        with queue.locked() as state:
            state["tasks"][task["id"]]["scheduler_exit_observation"] = observed
    active.clear()


def run_parallel(queue, session_file, config, *, pool=None, no_ready_timeout_s=30):
    """空闲且就绪的标签即时领任务；依赖、暂停和失败隔离仍由原队列判断。

    全局故障停止新的派发，并要求本队列其他子进程协作停下；不释放失败任务租约。
    """
    pool = pool or WorkerPoolSession(session_file)
    snapshots = QueueSnapshot(queue.path)
    verify_parallel_releases(snapshots.read())
    pool.configure_pool(config["pool_id"], config["target_ids"], config["environment"])
    released = set()
    retry_after = {}
    active = {}
    outcome = None
    idle_since = None
    last_probe = 0
    slots = []
    entry_urls = {}
    probe_failures = 0
    manual_idle_version = None
    next_probe = 0
    with ThreadPoolExecutor(
        max_workers=len(config["target_ids"]), thread_name_prefix="runner-tab"
    ) as executor:
        try:
            while True:
                # 先回收全部完成项，避免快任务等待慢任务结束后才能再次领任务。
                for future in [future for future in active if future.done()]:
                    task = active[future]
                    try:
                        result = future.result()
                    except Exception as error:  # noqa: BLE001 - 保留任务与租约，不重派
                        result = {
                            "status": "blocked",
                            "block_review": {"state": "mechanical"},
                            "reason": "QUEUE_CHILD_EXCEPTION:" + type(error).__name__,
                        }
                    queue.finish(task["id"], result)
                    active.pop(future)
                    last_probe = 0
                    next_probe = 0
                state = snapshots.read()
                if (queue.root / "STOP").exists():
                    outcome = "USER_STOP"
                elif state.get("blocking_item"):
                    outcome = "BLOCKED_PRIORITY"
                if outcome:
                    _stop_owned_children(queue, active)
                    if not active:
                        return outcome
                    wait(active, timeout=0.2, return_when=FIRST_COMPLETED)
                    continue

                # 手动等待时只读文件版本；打开开关、点选路线或 STOP 均会唤醒领取。
                if not active and manual_idle_version == snapshots.version:
                    time.sleep(0.2)
                    continue
                release_pending = _release_completed(queue, pool, config, released, retry_after)
                ready_work = any(task["status"] == "ready" for task in state["tasks"].values())
                manual_wait = queue.awaiting_manual_route(state)
                need_probe = (
                    ready_work and not manual_wait and len(active) < len(config["target_ids"])
                )
                if need_probe and not active and idle_since is None:
                    idle_since = time.monotonic()
                if (
                    need_probe
                    and time.monotonic() >= next_probe
                    and time.monotonic() - last_probe >= 1
                ):
                    entry_urls = {}
                    try:
                        response = pool.pool_status()
                        slots = response["slots"]
                        if not isinstance(slots, list) or any(
                            not isinstance(slot, dict)
                            or slot.get("target_id") not in config["target_ids"]
                            for slot in slots
                        ):
                            raise Blocked("QUEUE_INVALID_POOL_STATUS")
                        if (
                            queue.requires_exact_queue_entry
                            and any(slot.get("ready") and not slot.get("busy") for slot in slots)
                            and any(
                                task["status"] == "ready"
                                and not task.get("browser_assignment")
                                and queue.parallel_entry_url(task) is not None
                                for task in state["tasks"].values()
                            )
                        ):
                            entry_urls = _entry_tab_urls(pool, config["target_ids"])
                        last_probe = time.monotonic()
                        probe_failures = 0
                    except Exception as error:
                        if not _readiness_timeout(error):
                            raise
                        probe_failures += 1
                        _record_probe_timeout(queue, error, probe_failures)
                        slots = []
                        next_probe = time.monotonic() + min(8, 2 ** min(probe_failures, 3))
                elif not need_probe:
                    slots = []
                active_targets = {
                    task["browser_assignment"]["target_id"] for task in active.values()
                }
                for slot in slots:
                    target = slot["target_id"]
                    if (
                        target not in config["target_ids"]
                        or target in active_targets
                        or slot.get("busy")
                    ):
                        continue
                    # 已失败的租约只能由原任务恢复；不能把页交给另一任务。
                    lease = slot.get("lease")
                    resumable = lease and any(
                        task["status"] == "ready"
                        and task.get("browser_assignment")
                        and task_scope(task["browser_assignment"]) == task_scope(lease)
                        for task in state["tasks"].values()
                    )
                    if not slot.get("ready") and not (resumable and slot.get("available")):
                        continue
                    task = queue.claim(os.getpid(), target_id=target, target_url=entry_urls.get(target))
                    if task is None:
                        continue
                    try:
                        binding = task["browser_assignment"]
                        pool.acquire_task(task_scope(binding))
                    except Exception as error:  # noqa: BLE001 - 获取回执未知也保留原绑定
                        queue.finish(
                            task["id"],
                            {
                                "status": "blocked",
                                "block_review": {"state": "mechanical"},
                                "reason": "QUEUE_TASK_LEASE_RECONCILE:" + type(error).__name__,
                            },
                        )
                        break
                    future = executor.submit(
                        queue.execute_task, task, session_file, task_binding=binding
                    )
                    active[future] = task
                    active_targets.add(target)
                state = snapshots.read()
                if state.get("blocking_item"):
                    continue
                if not active and queue.awaiting_manual_route(state) and not release_pending:
                    manual_idle_version = snapshots.version
                    idle_since = None
                    time.sleep(0.2)
                    continue
                report = diagnose(state)
                if not active:
                    pending = any(task["status"] == "ready" for task in state["tasks"].values())
                    if state["sealed"] and not pending and not release_pending:
                        finished = all(
                            task["status"] == "completed" for task in state["tasks"].values()
                        )
                        if finished:
                            # 全部安全归还后解除池模式，旧串行调用可继续使用原pin。
                            pool.configure_pool(config["pool_id"], [], config["environment"])
                        return "FINISHED" if finished else "FINISHED_WITH_BLOCKED_DEPENDENCIES"
                    if state["sealed"] and not report["eligible"] and not release_pending:
                        return "FINISHED_WITH_BLOCKED_DEPENDENCIES"
                    idle_since = time.monotonic() if idle_since is None else idle_since
                    if time.monotonic() - idle_since >= no_ready_timeout_s:
                        atomic_json(
                            queue.root / "idle-report.json",
                            {
                                **report,
                                "reason": "NO_READY_TAB_OR_EXECUTABLE_TASK",
                                "slots": slots,
                            },
                        )
                        return "PARALLEL_IDLE_NO_READY_TAB"
                else:
                    idle_since = None
                if active:
                    wait(active, timeout=0.2, return_when=FIRST_COMPLETED)
                else:
                    time.sleep(0.2)
        except Exception as error:
            _finish_interrupted(queue, active, error)
            raise
