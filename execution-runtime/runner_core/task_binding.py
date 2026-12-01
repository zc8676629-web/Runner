"""校验并行任务的标签租约，并为单任务执行保留环境与目标两层互斥。

队列保存绑定文件；子进程只接受与本计划和运行目录一致的文件，不据此扩大业务授权。
"""

import fcntl
import json
import math
import re
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .engine import Blocked, digest

SCOPE_FIELDS = ("pool_id", "task_id", "target_id", "lease_id")


def validate_binding(binding, *, environment=None, run_dir=None, plan=None):
    """拒绝不完整、跨环境、跨运行目录或跨计划使用的任务绑定。"""
    if (
        not isinstance(binding, dict)
        or binding.get("schema") != 1
        or any(
            not isinstance(binding.get(key), str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", binding[key])
            for key in SCOPE_FIELDS
        )
        or not isinstance(binding.get("environment"), str)
        or not binding["environment"].startswith(("http://", "https://"))
    ):
        raise Blocked("INVALID_TASK_BINDING")
    if environment is not None and binding["environment"] != environment:
        raise Blocked("TASK_BINDING_ENVIRONMENT_MISMATCH")
    if run_dir is not None:
        out = Path(run_dir).resolve()
        if (
            binding.get("run_dir") != str(out)
            or binding.get("queue_root") != str(out.parent.parent)
            or binding["task_id"] != out.name
            or out.parent.name != "runs"
        ):
            raise Blocked("TASK_BINDING_RUN_MISMATCH")
    if plan is not None and binding.get("plan_hash") != digest(plan):
        raise Blocked("TASK_BINDING_PLAN_MISMATCH")
    return binding


def load_binding(path, *, plan, run_dir):
    """仅在启动时读取队列已经落盘的绑定；计划与授权另行核验。"""
    binding = json.loads(Path(path).read_text())
    return validate_binding(binding, environment=plan["environment"], run_dir=run_dir, plan=plan)


@contextmanager
def execution_locks(lock_dir, environment, binding=None, *, timeout_s=None):
    """串行任务持环境独占锁；并行任务共享环境锁并独占其固定标签。

    原环境锁仍然保留，因此旧串行执行器不能与并行执行器交叉操作。
    同标签即使被另一队列或异常子进程持有，也不会重复执行。
    默认仍立即尝试一次并保留 BlockingIOError；显式 timeout_s 对两层实际持锁
    共用一个有限等待预算，超时返回 EXECUTION_LOCK_WAIT_TIMEOUT，不接触浏览器。
    """
    if timeout_s is not None and (
        isinstance(timeout_s, bool)
        or not isinstance(timeout_s, (int, float))
        or not math.isfinite(timeout_s)
        or not 0 <= timeout_s <= 3600
    ):
        raise ValueError("INVALID_EXECUTION_LOCK_TIMEOUT")
    deadline = None if timeout_s is None else time.monotonic() + timeout_s

    def acquire(handle, mode, scope):
        while True:
            try:
                fcntl.flock(handle, mode | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if deadline is None:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Blocked("EXECUTION_LOCK_WAIT_TIMEOUT: " + scope) from None
                time.sleep(min(0.05, remaining))

    root = Path(lock_dir)
    root.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        environment_lock = stack.enter_context((root / (digest(environment) + ".lock")).open("a"))
        mode = fcntl.LOCK_SH if binding else fcntl.LOCK_EX
        acquire(environment_lock, mode, "environment")
        if binding:
            validate_binding(binding, environment=environment)
            target_lock = stack.enter_context(
                (root / ("target-" + digest(binding["target_id"]) + ".lock")).open("a")
            )
            acquire(target_lock, fcntl.LOCK_EX, "target")
        yield
