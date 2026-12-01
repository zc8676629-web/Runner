"""复用现有pin连接核对原生下载和本机实际文件，不修改Chrome下载行为。

先持久化本轮意图和目录基线，原生点击仍由ExistingSession派发。下载后绑定站点
fetch/Blob/锚点与新增文件，检查大小和SHA256；回执未知时只核查，不重新点击。
"""

import hashlib
import json
import os
import re
import stat
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

from .engine import Blocked, atomic_json, digest


def _filename(value):
    return (
        isinstance(value, str)
        and bool(value)
        and value not in {".", ".."}
        and not re.search(r"[/\\\x00-\x1f\x7f]", value)
        and len(value.encode("utf-8")) <= 255
    )


def validate_download(step, environment=None):
    """校验显式下载声明；只读本机目录留到运行时，不猜目录或改写文件名。"""
    spec = step.get("download")
    if (
        step.get("op") != "click"
        or step.get("page_handoff")
        or step.get("allow_preexisting") is not False
        or not isinstance(spec, dict)
        or set(spec)
        - {"version", "mechanism", "directory", "filename_policy", "files", "response_binding"}
        or not {"version", "mechanism", "directory", "filename_policy", "files"} <= set(spec)
        or type(spec.get("version")) is not int
        or spec["version"] != 1
        or spec["mechanism"] != "fetch_blob_anchor"
        or spec["filename_policy"] != "site"
        or not isinstance(spec["directory"], str)
        or not Path(spec["directory"]).is_absolute()
        or not isinstance(spec["files"], list)
        or not (0 if "response_binding" in spec else 1) <= len(spec["files"]) <= 20
    ):
        raise ValueError("INVALID_NATIVE_DOWNLOAD_SPEC")
    if "response_binding" in spec:
        binding = spec["response_binding"]
        if (
            spec["files"]
            or not isinstance(binding, dict)
            or set(binding) != {"url", "method", "body", "statuses", "success", "fields"}
            or binding.get("method") != "POST"
            or not isinstance(binding.get("body"), dict)
            or not isinstance(binding.get("url"), str)
            or binding.get("statuses") != [200, 201]
            or not isinstance(binding.get("success"), dict)
            or set(binding["success"]) != {"path", "equals"}
            or not isinstance(binding.get("fields"), dict)
            or set(binding["fields"]) != {"url", "name", "bytes"}
            or step.get("effects", {}).get("real_backend_write") is not True
            or step.get("effects", {}).get("operation") not in {"create", "update"}
        ):
            raise ValueError("INVALID_NATIVE_DOWNLOAD_RESPONSE_BINDING")
        api = urlsplit(binding["url"])
        if (
            api.scheme not in {"http", "https"}
            or not api.netloc
            or api.username
            or api.password
            or api.fragment
        ):
            raise ValueError("INVALID_NATIVE_DOWNLOAD_RESPONSE_BINDING")
        if environment and (api.scheme, api.netloc) != (
            urlsplit(environment).scheme,
            urlsplit(environment).netloc,
        ):
            raise ValueError("NATIVE_DOWNLOAD_RESPONSE_BINDING_ORIGIN_MISMATCH")
        for path in [binding["success"]["path"], *binding["fields"].values()]:
            if (
                not isinstance(path, str)
                or not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", path)
                or set(path.split(".")) & {"__proto__", "prototype", "constructor"}
            ):
                raise ValueError("INVALID_NATIVE_DOWNLOAD_RESPONSE_PATH")
        if type(binding["success"]["equals"]) not in {str, int, bool}:
            raise ValueError("INVALID_NATIVE_DOWNLOAD_RESPONSE_SUCCESS")
    urls = set()
    for item in spec["files"]:
        if (
            not isinstance(item, dict)
            or set(item) - {"source_url", "expected_bytes", "suggested_filename", "sha256"}
            or not isinstance(item.get("source_url"), str)
            or type(item.get("expected_bytes")) is not int
            or not 0 < item["expected_bytes"] <= 2**32
        ):
            raise ValueError("INVALID_NATIVE_DOWNLOAD_FILE")
        url = urlsplit(item["source_url"])
        if (
            url.scheme not in {"http", "https"}
            or not url.netloc
            or url.username
            or url.password
            or url.fragment
        ):
            raise ValueError("INVALID_NATIVE_DOWNLOAD_SOURCE")
        if item["source_url"] in urls:
            raise ValueError("NATIVE_DOWNLOAD_SOURCE_MUST_BE_UNIQUE")
        urls.add(item["source_url"])
        if "suggested_filename" in item and not _filename(item["suggested_filename"]):
            raise ValueError("INVALID_NATIVE_DOWNLOAD_FILENAME")
        if "sha256" in item and (
            not isinstance(item["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"])
        ):
            raise ValueError("INVALID_NATIVE_DOWNLOAD_HASH")
    return spec


def _location(session, step):
    root = getattr(session, "run_dir", None)
    if root is None:
        raise Blocked("NATIVE_DOWNLOAD_PERSISTENT_RUN_DIRECTORY_REQUIRED")
    plan_hash = getattr(session, "download_intent_plan_hash", None) or digest(session.plan)
    intent = digest({"plan_hash": plan_hash, "step": step["id"], "download": step["download"]})
    return Path(root) / "native-downloads" / (intent + ".json"), intent


def _name_hash(name):
    return hashlib.sha256(
        unicodedata.normalize("NFC", name).encode("utf-8", "surrogatepass")
    ).hexdigest()


def _evaluate(session, match_url, op, intent, *, rpc_timeout=None, **values):
    script = Path(__file__).with_name("native_download_capture.js").read_text().strip().rstrip(";")
    args = {"op": op, "intent_id": intent, **values}
    expression = "(" + script + ")(" + json.dumps(args, ensure_ascii=False) + ")"
    if rpc_timeout is None:
        return session.entry_guard_eval(match_url, expression)
    return session.entry_guard_eval(match_url, expression, timeout=rpc_timeout)


def arm_download(session, step, snapshot):
    """在原生派发前保存目录基线并安装本次观察，旧未知意图绝不重置。"""
    spec = validate_download(step, session.plan.get("environment"))
    path, intent = _location(session, step)
    root = Path(spec["directory"]).resolve(strict=True)
    if not root.is_dir():
        raise Blocked("NATIVE_DOWNLOAD_DIRECTORY_NOT_AVAILABLE")
    record = json.loads(path.read_text()) if path.exists() else None
    if record and record["status"] != "not_dispatched":
        raise Blocked("NATIVE_DOWNLOAD_ALREADY_ARMED_DO_NOT_REPLAY")
    record = {
        "intent_id": intent,
        "status": "armed",
        "page_url": snapshot["url"],
        "directory": str(root),
        "baseline": [_name_hash(p.name) for p in root.iterdir()],
        "files": spec["files"],
        "seen": {},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(path, record)
    result = _evaluate(
        session,
        snapshot["url"],
        "install",
        intent,
        page_url=snapshot["url"],
        files=spec["files"],
        **({"response_binding": spec["response_binding"]} if "response_binding" in spec else {}),
    )
    if result.get("armed") is not True:
        record.update(status="not_dispatched", capture=result)
        atomic_json(path, record)
        return {
            "dispatched": False,
            "reason": result.get("reason", "NATIVE_DOWNLOAD_CAPTURE_FAILED"),
            "terminal": True,
        }
    record["capture"] = result
    atomic_json(path, record)
    return None


def record_download_receipt(session, step, receipt):
    """记录真实回执；只有明确未派发才撤销观察，未知保持原意图。"""
    path, intent = _location(session, step)
    if not path.exists():
        return
    record = json.loads(path.read_text())
    record["receipt"] = receipt
    if receipt.get("dispatched") is False:
        capture = _evaluate(session, record["page_url"], "cancel", intent, dispatched=False)
        record.update(
            status="not_dispatched" if capture.get("cancelled") else "uncertain", capture=capture
        )
    else:
        record["status"] = "dispatched" if receipt.get("dispatched") is True else "uncertain"
    atomic_json(path, record)


def release_unmatched_download_capture(session, step):
    """收尾时释放自己的未匹配监听，保留旧派发状态及全部证据。"""
    path, intent = _location(session, step)
    if not path.exists():
        return None
    record = json.loads(path.read_text())
    if (
        (record.get("receipt") or {}).get("dispatched") is not True
        or record.get("capture", {}).get("listener_active") is not True
    ):
        return None
    try:
        capture = _evaluate(
            session,
            record["page_url"],
            "release_unmatched",
            intent,
            rpc_timeout=2,
            dispatched=True,
        )
    except Exception as error:
        cleanup = {"status": "release_unavailable", "error_type": type(error).__name__}
    else:
        if capture.get("missing"):
            cleanup = {"status": "missing"}
        else:
            record["capture"] = capture
            released = capture.get("released") is True
            cleanup = {"status": "released" if released else "matched_transfer_retained"}
    record["listener_cleanup"] = cleanup
    atomic_json(path, record)
    return cleanup


def _matches_native_name(actual, requested):
    actual, requested = (unicodedata.normalize("NFC", value) for value in (actual, requested))
    suffix = Path(requested).suffix
    stem = requested[: -len(suffix)] if suffix else requested
    return (
        re.fullmatch(re.escape(stem) + r"(?: \([1-9]\d*\))?" + re.escape(suffix), actual)
        is not None
    )


def _file_proof(path, expected):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size != expected:
            raise Blocked("NATIVE_DOWNLOAD_FILE_CHANGED")
        content = hashlib.sha256()
        while chunk := os.read(fd, 1024 * 1024):
            content.update(chunk)
        after = os.fstat(fd)
        if (before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ):
            raise Blocked("NATIVE_DOWNLOAD_FILE_CHANGED")
        return content.hexdigest()
    finally:
        os.close(fd)


def observe_download(session, step, snapshot):
    """将产品后置与真实新增文件取交集；站点锚点点击本身不能当下载完成。"""
    spec = validate_download(step, session.plan.get("environment"))
    path, intent = _location(session, step)
    product_after = snapshot.get("after") is True or snapshot.get("after") == step["after"]
    snapshot["after"] = None
    if not path.exists():
        return snapshot
    record = json.loads(path.read_text())
    capture = _evaluate(session, record["page_url"], "read", intent)
    live_capture_missing = capture.get("missing") is True
    if not live_capture_missing:
        record["capture"] = capture
    else:
        capture = record.get("capture", {})
    if capture.get("error"):
        atomic_json(path, record)
        raise Blocked("NATIVE_" + capture["error"])
    events = capture.get("files", [])
    files = spec["files"]
    if spec.get("response_binding") and events:
        files = [
            {
                key: event[key]
                for key in ("source_url", "expected_bytes", "suggested_filename")
                if key in event
            }
            for event in events
        ]
        fixed = {key: value for key, value in spec.items() if key != "response_binding"}
        validate_download(
            {"op": "click", "allow_preexisting": False, "download": {**fixed, "files": files}}
        )
    artifacts = []
    root = Path(record["directory"])
    names_used = set()
    complete = len(events) == len(files) and bool(events)
    for item, event in zip(files, events):
        if event.get("state") != "anchor_clicked":
            complete = False
            continue
        name = event.get("download_name")
        if (
            not _filename(name)
            or event.get("source_url") != item["source_url"]
            or event.get("blob_bytes") != item["expected_bytes"]
        ):
            atomic_json(path, record)
            raise Blocked("NATIVE_DOWNLOAD_SOURCE_NAME_OR_SIZE_MISMATCH")
        # 并行标签会共用 Chrome 的下载目录和原生重名后缀。
        # 用本页实际 Blob 的字节数排除另一标签的同名文件，再判断归属是否唯一。
        candidates = []
        for candidate in root.iterdir():
            if _name_hash(candidate.name) in record["baseline"] or not _matches_native_name(
                candidate.name, name
            ):
                continue
            info = candidate.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise Blocked("NATIVE_DOWNLOAD_REGULAR_FILE_REQUIRED")
            if info.st_size == item["expected_bytes"]:
                candidates.append((candidate, info))
        if len(candidates) > 1 and item.get("sha256"):
            candidates = [
                (candidate, info)
                for candidate, info in candidates
                if _file_proof(candidate, item["expected_bytes"]) == item["sha256"]
            ]
            if not candidates:
                raise Blocked("NATIVE_DOWNLOAD_HASH_MISMATCH")
        if len(candidates) > 1:
            raise Blocked("NATIVE_DOWNLOAD_NEW_FILE_AMBIGUOUS")
        if not candidates:
            complete = False
            continue
        file, info = candidates[0]
        fingerprint = [info.st_ino, info.st_size, info.st_mtime_ns]
        if record["seen"].get(file.name) != fingerprint:
            record["seen"][file.name] = fingerprint
            complete = False
            continue
        sha = _file_proof(file, item["expected_bytes"])
        if item.get("sha256") and sha != item["sha256"]:
            raise Blocked("NATIVE_DOWNLOAD_HASH_MISMATCH")
        if file.name in names_used:
            raise Blocked("NATIVE_DOWNLOAD_NEW_FILE_AMBIGUOUS")
        names_used.add(file.name)
        artifacts.append({"name": file.name, "size": info.st_size, "sha256": sha})
    if complete and capture.get("listener_active") is False:
        record.update(status="verified", artifacts=artifacts)
        if product_after and snapshot.get("identity_ok") is True:
            snapshot["after"] = step["after"]
    atomic_json(path, record)
    unmatched = capture.get("unmatched_activity", {})
    if unmatched and any(unmatched.values()):
        snapshot["wait_diagnostic"] = {
            **(snapshot.get("wait_diagnostic") or {}),
            "native_download_unmatched_activity": unmatched,
        }
    snapshot.setdefault("facts", {})["native_download"] = {
        "intent_id": intent,
        "status": record["status"],
        "files": record.get("artifacts", []),
        "listener_active": capture.get("listener_active"),
        "pending_transfer": (
            record["status"] == "dispatched"
            and snapshot.get("identity_ok") is True
            and not live_capture_missing
            and capture.get("listener_active") is True
            and any(
                event.get("state") in {"fetching", "blob_ready"}
                and (event.get("response_status") is None
                     or 200 <= event["response_status"] < 300)
                for event in events
            )
        ),
    }
    return snapshot
