"""只在队列文件变化时重新读取完整快照，减少空闲解析开销。

发布方原子替换文件；修改队列仍必须在 TaskQueue 的事务锁内重新读取。"""

import json
import os
from pathlib import Path


def fingerprint(stat):
    """提取文件身份和修改版本，用于检测原子替换而非只看修改秒数。"""
    return (
        stat.st_dev,
        stat.st_ino,
        stat.st_size,
        stat.st_mtime_ns,
        stat.st_ctime_ns,
    )


class QueueSnapshot:
    """缓存未变化的队列只读快照；写入仍须使用队列事务锁。"""

    def __init__(self, path):
        self.path = Path(path)
        self.version = None
        self.state = None
        self.loads = 0

    def read(self):
        """读取完整且版本一致的队列文件，变化冲突时有限重读。"""
        current = fingerprint(self.path.stat())
        if self.state is not None and current == self.version:
            return self.state
        # Publishers rename complete files. Detect an intervening rename rather
        # than associating bytes from the old inode with the new file version.
        for _ in range(3):
            with self.path.open(encoding="utf-8") as handle:
                opened = fingerprint(os.fstat(handle.fileno()))
                raw = handle.read()
                finished = fingerprint(os.fstat(handle.fileno()))
            if opened != finished or finished != fingerprint(self.path.stat()):
                continue
            state = json.loads(raw)
            self.state = state
            self.version = finished
            self.loads += 1
            return state
        raise OSError("QUEUE_CHANGED_DURING_READ")
