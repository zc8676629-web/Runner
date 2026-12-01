"""采样队列及子进程存活状态，独立写出监控心跳。

生成耗时和进程失联分别记录，避免把后台慢误判成执行器退出。"""

import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .queue_snapshot import QueueSnapshot


def stamp():
    """生成 UTC 心跳时间戳。"""
    return datetime.now(timezone.utc).isoformat()


def process_alive(pid):
    """只读判断指定 PID 是否仍存在。"""
    try:
        number = int(pid)
        if number <= 0:
            return None
        os.kill(number, 0)
    except (TypeError, ValueError):
        return None
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def child_observation(root, task, *, at=None):
    """读取子进程心跳、结果和进程状态，区分生成慢与执行失去响应。"""
    at = time.time() if at is None else at
    pid = task.get("child_pid")
    result = {"pid": pid, "alive": process_alive(pid), "observed_at": stamp()}
    file = Path(root) / "runs" / task["id"] / "execution-heartbeat.json"
    try:
        heartbeat = json.loads(file.read_text())
        if heartbeat.get("pid") == pid:
            result.update(
                heartbeat_age_s=max(0, at - file.stat().st_mtime),
                heartbeat_source=str(file),
                execution={
                    key: heartbeat.get(key)
                    for key in (
                        "pid",
                        "step",
                        "status",
                        "observations",
                        "last_page_progress_at",
                        "page_progress_age_s",
                    )
                },
            )
    except (OSError, ValueError, TypeError):
        pass
    if "heartbeat_age_s" not in result:
        started = task.get("child_started_epoch")
        result["heartbeat_age_s"] = max(0, at - started) if started is not None else None
        result["heartbeat_source"] = "launch grace; matching engine heartbeat not yet observed"
    return result


def write_heartbeat(path, value):
    """原子保存监控样本，避免监控端读到半份状态。"""
    path = Path(path)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class QueueHeartbeat:
    """以独立线程采样队列与子进程状态，避免等待子任务时监控失联。"""

    def __init__(self, root, *, interval=1.0):
        self.root = Path(root)
        self.interval = interval
        self.event = threading.Event()
        self.thread = None
        self.state = "starting"
        self.started_at = stamp()
        self.writes = 0
        self.queue_snapshot = QueueSnapshot(self.root / "queue.json")

    def sample(self):
        """读取当前队列和子进程观察结果，构造一个心跳样本。"""
        value = {
            "pid": os.getpid(),
            "owner": "queue",
            "live_dispatch": True,
            "state": self.state,
            "started_at": self.started_at,
            "at": stamp(),
            "model_calls": 0,
            "writes": self.writes + 1,
        }
        try:
            queue = self.queue_snapshot.read()
            value["blocking_item"] = queue.get("blocking_item")
            value["children"] = [
                {"task_id": task["id"], **child_observation(self.root, task)}
                for task in queue.get("tasks", {}).values()
                if task.get("status") == "running" or task.get("liveness") == "orphaned_active"
            ]
        except (OSError, ValueError, KeyError, TypeError) as error:
            value["read_error"] = type(error).__name__
        write_heartbeat(self.root / "queue-heartbeat.json", value)
        self.writes += 1

    def _loop(self):
        while not self.event.wait(self.interval):
            try:
                self.sample()
            except OSError:
                # The runner's foreground checks still guard execution; a local
                # telemetry write error cannot become a model/API retry loop.
                self.state = "heartbeat_write_error"

    def start(self):
        """启动唯一后台采样线程，不调用模型或浏览器。"""
        self.sample()
        self.thread = threading.Thread(target=self._loop, name="queue-heartbeat", daemon=True)
        self.thread.start()
        return self

    def stop(self, state):
        """通知采样线程结束并完成有限等待。"""
        self.event.set()
        if self.thread:
            self.thread.join(timeout=self.interval + 1)
        self.state = state
        self.sample()
