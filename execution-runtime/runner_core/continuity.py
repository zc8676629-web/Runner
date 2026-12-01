"""为单个执行进程提供无模型等待、变化统计和进度心跳。

页面事件只负责唤醒重读，具体能否继续由 Engine 的条件检查决定。"""

import os
from datetime import datetime, timezone


class Continuity:
    """附着在 Engine 上的无模型等待和心跳辅助器。"""

    def __init__(self, engine):
        self.engine = engine
        self.last_write = -float("inf")
        self.last_fingerprint = None
        self.last_change = engine.clock()
        self.unchanged = 0
        self.stats = engine.state.setdefault(
            "continuity", {"observations": 0, "event_waits": 0, "timer_waits": 0}
        )

    def observe(self, step, snapshot):
        """记录观察次数和页面摘要变化，供等待节奏与存活监控使用。"""
        from .engine import digest

        self.stats["observations"] += 1
        fingerprint = digest(
            {
                key: snapshot.get(key)
                for key in ("url", "ready", "after", "wait_diagnostic", "page", "page_revision")
            }
        )
        if fingerprint != self.last_fingerprint:
            self.last_change = self.engine.clock()
            self.last_fingerprint = fingerprint
            self.unchanged = 0
        else:
            self.unchanged += 1
        self.heartbeat(step, snapshot)

    def heartbeat(self, step=None, snapshot=None, *, force=False):
        """至多按秒发布执行步骤、状态和最近页面变化时间。"""
        from .engine import atomic_json

        engine = self.engine
        if not force and engine.clock() - self.last_write < 1:
            return
        self.last_write = engine.clock()
        atomic_json(
            engine.path.with_name("execution-heartbeat.json"),
            {
                "pid": os.getpid(),
                "at": datetime.now(timezone.utc).isoformat(),
                "status": engine.state.get("status"),
                "step": (step or engine.current_step).get("id"),
                "step_state": engine.state.get("actions", {})
                .get((step or engine.current_step).get("id"), {})
                .get("status"),
                "identity": engine.state.get("identity"),
                "last_page_change_age_s": round(engine.clock() - self.last_change, 3),
                "diagnostic": (snapshot or {}).get("wait_diagnostic"),
                **self.stats,
            },
        )

    def wait(self, step, snapshot, remaining):
        """优先使用有限页面事件等待；条件不满足时按剩余预算退回定时等待。"""
        engine = self.engine
        policy = engine.plan.get("wait_policy", {})
        wait = engine.poll
        if policy.get("kind") == "page_events":
            if self.unchanged >= policy.get("fast_polls", 3):
                wait = policy.get("max_wait_ms", 600) / 1000
            wait = min(wait, max(0, remaining))
            operation = getattr(engine.adapter, "wait_for_change", None)
            active_state = (snapshot.get("wait_diagnostic") or {}).get("active_state")
            if (
                operation and snapshot.get("page_revision") is not None
                and wait > 0 and active_state != "generating"
            ):
                result = operation(step, snapshot, engine.state.get("identity"), wait)
                self.stats["event_waits"] += 1
                if result is not None:
                    if result.get("reason") == "changed":
                        self.stats["event_wakeups"] = self.stats.get("event_wakeups", 0) + 1
                    return
        self.stats["timer_waits"] += 1
        engine.sleep(min(wait, max(0, remaining)))
