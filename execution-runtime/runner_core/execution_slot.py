"""等待现有执行互斥释放，供批次编排复用；不替代子执行器的最终锁校验。"""

import math
import time

from .engine import Blocked
from .task_binding import execution_locks


def wait_for_execution_slot(lock_dir, environment, *, binding=None, timeout_s=600):
    """只探测已确定环境/标签的可用时机，不终止占用者或授予浏览器写入权限。

    返回时释放探测锁；真正执行仍由原run.py重新获取同一把锁。竞争窗口中原互斥
    继续拒绝并发派发，调用者不能根据一次探测绕过子执行器锁。
    """
    if (
        isinstance(timeout_s, bool)
        or not isinstance(timeout_s, (int, float))
        or not math.isfinite(timeout_s)
        or timeout_s < 0
        or timeout_s > 3600
    ):
        raise ValueError("INVALID_EXECUTION_SLOT_TIMEOUT")
    started = time.monotonic()
    while True:
        try:
            with execution_locks(lock_dir, environment, binding):
                return {"available": True, "waited_s": round(time.monotonic() - started, 3)}
        except BlockingIOError:
            elapsed = time.monotonic() - started
            if elapsed >= timeout_s:
                raise Blocked("EXECUTION_SLOT_WAIT_TIMEOUT") from None
            time.sleep(min(0.2, timeout_s - elapsed))
