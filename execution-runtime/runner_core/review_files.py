"""原子保存内容寻址的审核输入；供各产品采集钩子共用，不连接外部服务。"""

import hashlib
import os
import uuid

from .engine import Blocked


def store_artifact(directory, name, data, kind, **metadata):
    checksum = hashlib.sha256(data).hexdigest()
    path = directory / (checksum + name)
    if not path.exists():
        temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
        try:
            temporary.write_bytes(data)
            try:
                os.link(temporary, path)
            except FileExistsError:
                pass  # 同字节多来源并行采集时，复用已经原子发布的同一份产物。
        finally:
            temporary.unlink(missing_ok=True)
    if hashlib.sha256(path.read_bytes()).hexdigest() != checksum:
        raise Blocked("REVIEW_PREPARED_FILE_CHANGED")
    return {"path": str(path), "sha256": checksum, "kind": kind, **metadata}
