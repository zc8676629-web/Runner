"""准备上传文件的固定元数据，校验计划并复用已有 worker 传递本机路径。

文件内容只在准备阶段分块计算摘要；执行时由 worker 再验内容后原生上传。
本模块不判断页面上传／解析成功，也不把整个视频编码进 JSON。
"""

import hashlib
import json
import os
import re
import stat
import urllib.request
from pathlib import Path

from .engine import Blocked
from .rpc_transport import RpcTransportError, encode_session_payload, read_rpc_json, worker_error

MAX_FILES = 32
DEFAULT_TIMEOUT_MS = 30000
MAX_TIMEOUT_MS = 60000


def validate_upload(step):
    """只校验上传契约，不读文件、不连接浏览器；返回允许执行的元数据。"""
    upload = step.get("upload")
    if not isinstance(upload, dict) or set(upload) - {"files", "timeout_ms"}:
        raise ValueError("INVALID_UPLOAD_SPEC")
    timeout = upload.get("timeout_ms", DEFAULT_TIMEOUT_MS)
    if type(timeout) is not int or not 100 <= timeout <= MAX_TIMEOUT_MS:
        raise ValueError("INVALID_UPLOAD_TIMEOUT")
    files = upload.get("files")
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_FILES:
        raise ValueError("INVALID_UPLOAD_FILE_COUNT")
    seen = set()
    for item in files:
        if not isinstance(item, dict) or set(item) != {"path", "size", "sha256"}:
            raise ValueError("INVALID_UPLOAD_FILE")
        name = item["path"]
        if not isinstance(name, str) or not name or "\0" in name or not Path(name).is_absolute():
            raise ValueError("UPLOAD_PATH_MUST_BE_ABSOLUTE")
        normalized = os.path.normpath(name)
        if normalized in seen:
            raise ValueError("DUPLICATE_UPLOAD_FILE")
        seen.add(normalized)
        if type(item["size"]) is not int or not 0 <= item["size"] <= 2**53 - 1:
            raise ValueError("INVALID_UPLOAD_FILE_SIZE")
        if not isinstance(item["sha256"], str) or not re.fullmatch("[0-9a-f]{64}", item["sha256"]):
            raise ValueError("INVALID_UPLOAD_FILE_HASH")
    return upload


def prepare_files(paths, *, timeout_ms=DEFAULT_TIMEOUT_MS):
    """分块读取明确指定的普通文件，生成可固定到计划的大小和 SHA-256。

    不遍历目录，不限制文件类型或产品大小边界，保留空文件等负向测试输入。
    拒绝符号链接、目录和读取期间变化的文件；错误不回显个人完整路径。
    """
    if not isinstance(paths, (list, tuple)) or not 1 <= len(paths) <= MAX_FILES:
        raise ValueError("INVALID_UPLOAD_FILE_COUNT")
    if type(timeout_ms) is not int or not 100 <= timeout_ms <= MAX_TIMEOUT_MS:
        raise ValueError("INVALID_UPLOAD_TIMEOUT")
    result = []
    seen = set()
    for value in paths:
        path = Path(os.path.abspath(Path(value).expanduser()))
        try:
            if not stat.S_ISREG(path.lstat().st_mode):
                raise ValueError("UPLOAD_REQUIRES_REGULAR_FILE")
            canonical = str(path.resolve())
            if canonical in seen:
                raise ValueError("DUPLICATE_UPLOAD_FILE")
            seen.add(canonical)
            descriptor = os.open(
                path,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
            )
            with os.fdopen(descriptor, "rb") as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode) or path.is_symlink():
                    raise ValueError("UPLOAD_REQUIRES_REGULAR_FILE")
                checksum = hashlib.sha256()
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    checksum.update(chunk)
                after = os.fstat(stream.fileno())
                current = path.stat()
                fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
                if any(
                    getattr(before, key) != getattr(v, key)
                    for key in fields
                    for v in (after, current)
                ):
                    raise ValueError("UPLOAD_FILE_CHANGED_DURING_PREPARATION")
                result.append(
                    {"path": str(path), "size": after.st_size, "sha256": checksum.hexdigest()}
                )
        except OSError as error:
            raise ValueError("UPLOAD_FILE_UNAVAILABLE") from error
    upload = {"files": result, "timeout_ms": timeout_ms}
    validate_upload({"upload": upload})
    return upload


def file_evidence(upload):
    """只给日志记录文件名、大小和摘要，不把完整本机路径放进动作回执。"""
    return [
        {"name": Path(item["path"]).name, "size": item["size"], "sha256": item["sha256"]}
        for item in upload["files"]
    ]


def verify_retained_upload_files(step):
    """重传按钮派发前复核固定文件，仍由产品证明页面保留的是同一个文件对象。"""
    expected = validate_upload(step)
    try:
        actual = prepare_files([item["path"] for item in expected["files"]])
    except ValueError as exc:
        raise Blocked("CLICK_UPLOAD_SOURCE_UNAVAILABLE_OR_CHANGED") from exc
    if actual["files"] != expected["files"]:
        raise Blocked("CLICK_UPLOAD_SOURCE_UNAVAILABLE_OR_CHANGED")
    return file_evidence(actual)


def execute_upload(session, step, target, snapshot, identity):
    """在产品 guard 后单次调用现有 worker；送达不明返回未知，禁止自动重传。"""
    upload = validate_upload(step)
    if "native_upload" not in getattr(session, "capabilities", set()):
        return {"dispatched": False, "terminal": True, "reason": "UPLOAD_WORKER_UPGRADE_REQUIRED"}
    if not step.get("_upload_id"):
        return {"dispatched": False, "terminal": True, "reason": "UPLOAD_EXECUTION_ID_REQUIRED"}
    guard = session.request("guard", step, identity, target=target, token=snapshot["token"])
    if not guard.get("guarded"):
        return {"dispatched": False, "reason": guard.get("reason", "guard_failed")}
    connection = json.loads(session.state_file.read_text())
    timeout = min(
        upload.get("timeout_ms", DEFAULT_TIMEOUT_MS),
        step.get("_upload_timeout_ms", MAX_TIMEOUT_MS),
    )
    request = urllib.request.Request(
        "http://127.0.0.1:" + str(connection["port"]) + "/",
        data=encode_session_payload(
            session,
            {
                "op": "native_upload",
                "args": {
                    "match": identity["url"] if identity else snapshot["url"],
                    "target": target,
                    "observationToken": snapshot["token"],
                    "files": upload["files"],
                    "uploadId": step["_upload_id"],
                    "timeoutMs": timeout,
                },
            },
        ),
        headers={session.header: connection["token"], "Content-Type": "application/json"},
    )
    try:
        result = read_rpc_json(request, timeout=timeout / 1000 + 5, operation="native_upload")
        if result.get("error"):
            raise worker_error("UPLOAD_WORKER_ERROR", result, request, operation="native_upload")
        if result.get("dispatched") not in (True, False, None):
            return {"dispatched": None, "reason": "INVALID_UPLOAD_RECEIPT"}
        return result
    except RpcTransportError as error:
        return {
            "dispatched": None,
            "reason": "UPLOAD_RPC_DELIVERY_UNKNOWN",
            "transport_error": error.diagnostic,
        }
