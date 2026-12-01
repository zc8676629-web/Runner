"""由接收方显式 API 契约驱动的有限 Gitee 上下文读取与缺陷提交。

默认 --check 零网络、不读取 Token 内容。GET 有界分页且完整成功后才发布结果；
POST 必须绑定当前审批和原始 payload，先落盘再单次发送，未知状态禁止重放。
本工具不猜企业 API，不替人确认授权，不记录认证头或提供方错误正文。
"""

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import stat
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

MAX_RESPONSE = 2 * 1024 * 1024
MAX_PAYLOAD = 1024 * 1024
MAX_OUTPUT = 32 * 1024 * 1024


class SyncError(ValueError):
    """可安全输出的本地错误码，不携带响应正文或凭据。"""


def digest(raw):
    """对原始字节取摘要，审批不受换行、空格或自动重排影响。"""
    return hashlib.sha256(raw).hexdigest()


def stamp():
    """保存 UTC 时间，便于串联本地提交账本。"""
    return datetime.now(timezone.utc).isoformat()


def read_json(path, *, limit=MAX_PAYLOAD):
    """有限读取本地 JSON；失败不向输出复制原文。"""
    try:
        raw = Path(path).read_bytes()
        if len(raw) > limit:
            raise SyncError("LOCAL_FILE_TOO_LARGE")
        return json.loads(raw), raw
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise SyncError("LOCAL_JSON_UNAVAILABLE") from None


def at(value, path):
    """只按显式字段/下标路径取值，不执行表达式或模糊搜索。"""
    if not isinstance(path, list):
        raise SyncError("INVALID_FIELD_PATH")
    try:
        for part in path:
            if isinstance(value, list) and type(part) is int:
                value = value[part]
            elif isinstance(value, dict) and isinstance(part, str):
                value = value[part]
            else:
                raise SyncError("MAPPED_FIELD_MISSING")
        return value
    except (KeyError, IndexError, TypeError):
        raise SyncError("MAPPED_FIELD_MISSING") from None


def origin(url):
    """只接受没有账号、查询和片段的 HTTPS 地址。"""
    try:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise SyncError("HTTPS_ORIGIN_REQUIRED")
        if (
            parsed.query
            or parsed.fragment
            or parsed.port is not None
            and not 1 <= parsed.port <= 65535
        ):
            raise SyncError("INVALID_API_ORIGIN")
        return f"https://{parsed.netloc}"
    except (ValueError, TypeError):
        raise SyncError("INVALID_API_ORIGIN") from None


def token_metadata(path):
    """只 stat 私有普通文件；检查模式不读取 Token 内容。"""
    try:
        file = Path(path).expanduser()
        info = file.lstat()
        if not file.is_absolute() or not stat.S_ISREG(info.st_mode):
            raise SyncError("TOKEN_NOT_REGULAR_FILE")
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise SyncError("TOKEN_FILE_NOT_PRIVATE")
        if info.st_size < 1 or info.st_size > 16384 or not info.st_mode & stat.S_IRUSR:
            raise SyncError("TOKEN_FILE_NOT_READABLE")
    except (OSError, TypeError):
        raise SyncError("TOKEN_FILE_UNAVAILABLE") from None
    return file


def validate_config(config):
    """检查接收方定义的真实契约；示例占位配置始终不可发请求。"""
    if not isinstance(config, dict) or config.get("schema") != 1:
        raise SyncError("CONFIG_SCHEMA_REQUIRED")
    if config.get("status") != "READY":
        raise SyncError("NEEDS_CONFIGURATION")
    base = config.get("base_url", "")
    base_origin = origin(base)
    allowed = config.get("allowed_origins")
    if not isinstance(allowed, list) or not allowed or any(origin(v) != v for v in allowed):
        raise SyncError("EXPLICIT_ALLOWED_ORIGINS_REQUIRED")
    if base_origin not in allowed:
        raise SyncError("BASE_ORIGIN_NOT_ALLOWED")
    header = config.get("token_header")
    if not isinstance(header, str) or not re.fullmatch(r"[A-Za-z0-9-]+", header):
        raise SyncError("INVALID_TOKEN_HEADER")
    if header.lower() in {"host", "content-length", "content-type", "connection"}:
        raise SyncError("RESERVED_TOKEN_HEADER")
    prefix = config.get("token_prefix", "")
    if not isinstance(prefix, str) or any(c in prefix for c in "\r\n"):
        raise SyncError("INVALID_TOKEN_PREFIX")
    token_metadata(config.get("token_file"))
    timeout = config.get("timeout_s", 20)
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 1 <= timeout <= 30:
        raise SyncError("INVALID_HTTP_TIMEOUT")
    operations = config.get("operations")
    if not isinstance(operations, dict) or not operations:
        raise SyncError("OPERATIONS_REQUIRED")
    for name, operation in operations.items():
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", name):
            raise SyncError("INVALID_OPERATION_NAME")
        if not isinstance(operation, dict) or operation.get("method") not in {"GET", "POST"}:
            raise SyncError("ONLY_GET_AND_POST_SUPPORTED")
        path = operation.get("path")
        if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
            raise SyncError("RELATIVE_API_PATH_REQUIRED")
        if any(c in path for c in ("?", "#", "\r", "\n")) or ".." in urllib.parse.unquote(
            path
        ).split("/"):
            raise SyncError("UNSAFE_API_PATH")
        if not isinstance(operation.get("query", {}), dict) or not isinstance(
            operation.get("path_params", {}), dict
        ):
            raise SyncError("INVALID_PARAMETER_MAPPING")
        if any(
            str(key).lower() in {"access_token", "token", "private_token", "authorization"}
            for key in operation.get("query", {})
        ):
            raise SyncError("CREDENTIAL_QUERY_FORBIDDEN")
        pagination = operation.get("pagination")
        if pagination:
            if operation["method"] != "GET" or not isinstance(pagination, dict):
                raise SyncError("INVALID_PAGINATION")
            for field, default, low, high in (
                ("limit", 10, 1, 100),
                ("page_start", 1, 0, 100000),
                ("page_size", 50, 1, 200),
            ):
                value = pagination.get(field, default)
                if type(value) is not int or not low <= value <= high:
                    raise SyncError("INVALID_PAGINATION_LIMIT")
            if not isinstance(pagination.get("page_param"), str) or not isinstance(
                pagination.get("items_path"), list
            ):
                raise SyncError("EXPLICIT_PAGINATION_MAPPING_REQUIRED")
            if (
                not isinstance(pagination.get("next_path"), list)
                and pagination.get("stop_when_short") is not True
            ):
                raise SyncError("EXPLICIT_PAGINATION_END_REQUIRED")
        if operation["method"] == "POST":
            fields = operation.get("ownership_fields", {})
            if not isinstance(fields, dict) or not all(
                isinstance(fields.get(k), list) and fields[k] for k in ("assignee", "priority")
            ):
                raise SyncError("EXPLICIT_ASSIGNEE_PRIORITY_MAPPING_REQUIRED")
            if "body_mapping" in operation and not isinstance(operation["body_mapping"], dict):
                raise SyncError("INVALID_BODY_MAPPING")
    for operation in operations.values():
        back = operation.get("readback")
        if back:
            if (
                not isinstance(back, dict)
                or operations.get(back.get("operation"), {}).get("method") != "GET"
            ):
                raise SyncError("GET_READBACK_OPERATION_REQUIRED")
            if not isinstance(back.get("matches"), list) or not back["matches"]:
                raise SyncError("EXPLICIT_READBACK_MATCHES_REQUIRED")
            bindings = back.get("bindings", {})
            if not isinstance(bindings, dict) or any(
                not isinstance(rule, dict)
                or len(rule) != 1
                or not set(rule).issubset({"payload_path", "response_path"})
                or not isinstance(next(iter(rule.values())), list)
                for rule in bindings.values()
            ):
                raise SyncError("INVALID_READBACK_BINDING")
            if any(
                not isinstance(match, dict)
                or set(match) != {"response_path", "payload_path"}
                or not all(isinstance(value, list) for value in match.values())
                for match in back["matches"]
            ):
                raise SyncError("INVALID_READBACK_FIELD_MAPPING")
            if "unique_items_path" in back and not isinstance(back["unique_items_path"], list):
                raise SyncError("INVALID_READBACK_UNIQUENESS_MAPPING")
    return config


def resolve(value, bindings):
    """只替换显式 $binding，不把响应 URL 或任意代码当作导航指令。"""
    if isinstance(value, dict):
        if set(value) != {"$binding"} or value["$binding"] not in bindings:
            raise SyncError("UNRESOLVED_REQUEST_BINDING")
        return bindings[value["$binding"]]
    return value


def target_url(config, operation, *, bindings=None, query_extra=None):
    """按批准的基址、相对路径和参数构造目标，最后再次核对 origin。"""
    bindings = bindings or {}
    params = {
        key: resolve(value, bindings) for key, value in operation.get("path_params", {}).items()
    }
    path = operation["path"]

    def replace(match):
        key = match.group(1)
        if key not in params or type(params[key]) not in (str, int):
            raise SyncError("PATH_PARAMETER_MISSING")
        return urllib.parse.quote(str(params[key]), safe="")

    path = re.sub(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", replace, path)
    if "{" in path or "}" in path:
        raise SyncError("INVALID_PATH_TEMPLATE")
    query = {key: resolve(value, bindings) for key, value in operation.get("query", {}).items()}
    query.update(query_extra or {})
    if any(
        not isinstance(key, str) or type(value) not in (str, int, bool)
        for key, value in query.items()
    ):
        raise SyncError("INVALID_QUERY_VALUE")
    target = config["base_url"].rstrip("/") + path
    if origin(target) not in config["allowed_origins"]:
        raise SyncError("TARGET_ORIGIN_NOT_ALLOWED")
    if query:
        target += "?" + urllib.parse.urlencode(query)
    return target


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """认证请求不自动跟随重定向，避免把 Token 发到另一个目标。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_transport(request, timeout):
    """标准库单次 HTTP；错误响应不读取正文，也没有自动重试。"""
    opener = urllib.request.build_opener(NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                raise SyncError("RESPONSE_TOO_LARGE")
            return response.status, raw
    except urllib.error.HTTPError as error:
        return error.code, b""


def session(config, transport):
    """仅真实请求阶段读取 Token，返回带调用计数的有限请求函数。"""
    file = token_metadata(config.get("token_file"))
    try:
        token = file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        raise SyncError("TOKEN_READ_FAILED") from None
    if not token or any(c in token for c in "\r\n"):
        raise SyncError("INVALID_TOKEN_CONTENT")
    counter = {"requests": 0}

    def request(method, url, body=None):
        if (
            urllib.parse.urlsplit(url).scheme != "https"
            or f"https://{urllib.parse.urlsplit(url).netloc}" not in config["allowed_origins"]
        ):
            raise SyncError("TARGET_ORIGIN_NOT_ALLOWED")
        headers = {
            "Accept": "application/json",
            config["token_header"]: config.get("token_prefix", "") + token,
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        counter["requests"] += 1
        try:
            status, raw = transport(req, config.get("timeout_s", 20))
        except Exception:
            raise SyncError("TRANSPORT_FAILED") from None
        if type(status) is not int:
            raise SyncError("INVALID_HTTP_ENVELOPE")
        if not 200 <= status < 300:
            raise SyncError("HTTP_REQUEST_REJECTED")
        if not isinstance(raw, bytes) or len(raw) > MAX_RESPONSE:
            raise SyncError("INVALID_HTTP_ENVELOPE")
        try:
            return json.loads(raw)
        except (ValueError, UnicodeError):
            raise SyncError("INVALID_RESPONSE_JSON") from None

    return request, counter


def atomic_save(path, value):
    """完整写入私有临时文件再替换，失败时保留此前有效结果。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    raw = json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")
    if len(raw) > MAX_OUTPUT:
        raise SyncError("OUTPUT_LIMIT_EXCEEDED")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".gitee-", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@contextmanager
def journal_lock(path):
    """单个提交账本独占锁；并行 Agent 不能同时重发同一提交。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path.with_name(path.name + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        with os.fdopen(descriptor, "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
    except BlockingIOError:
        raise SyncError("SUBMISSION_BUSY") from None


def operation_named(config, name, method):
    """显式限定操作名称及 HTTP 方法，读取路径不能被替换成提交。"""
    operation = config["operations"].get(name)
    if not isinstance(operation, dict) or operation.get("method") != method:
        raise SyncError("OPERATION_METHOD_MISMATCH")
    return operation


def read_context(config, name, output, *, transport=http_transport):
    """按契约有界读取所有页，完整成功后一次发布，不覆盖失败前的旧结果。"""
    validate_config(config)
    operation = operation_named(config, name, "GET")
    if Path(output).resolve() == Path(config["token_file"]).expanduser().resolve():
        raise SyncError("OUTPUT_CANNOT_REPLACE_TOKEN_FILE")
    request, count = session(config, transport)
    pages, items = [], []
    pagination = operation.get("pagination")
    page = pagination.get("page_start", 1) if pagination else None
    seen = set()
    for _ in range(pagination.get("limit", 10) if pagination else 1):
        query = {}
        if pagination:
            if page in seen:
                raise SyncError("PAGINATION_CYCLE")
            seen.add(page)
            query[pagination["page_param"]] = page
            if pagination.get("page_size_param"):
                query[pagination["page_size_param"]] = pagination.get("page_size", 50)
        response = request("GET", target_url(config, operation, query_extra=query))
        pages.append(response)
        if len(json.dumps(pages).encode()) > MAX_OUTPUT // 2:
            raise SyncError("READ_SIZE_LIMIT_EXCEEDED")
        if not pagination:
            break
        rows = at(response, pagination["items_path"])
        if not isinstance(rows, list):
            raise SyncError("PAGINATION_ITEMS_NOT_ARRAY")
        items.extend(rows)
        if len(items) > 10000:
            raise SyncError("READ_ITEM_LIMIT_EXCEEDED")
        if "next_path" in pagination:
            next_page = at(response, pagination["next_path"])
            if next_page in (None, False, "", 0):
                break
            if next_page is True:
                page += 1
            elif type(next_page) is int and next_page >= 0:
                page = next_page
            else:
                raise SyncError("PAGINATION_NEXT_MUST_BE_PAGE_NOT_URL")
        elif pagination.get("stop_when_short") and len(rows) < pagination.get("page_size", 50):
            break
        else:
            page += 1
    else:
        raise SyncError("READ_LIMIT_REACHED_INCOMPLETE")
    packet = {
        "schema": 1,
        "operation": name,
        "status": "COMPLETE",
        "collected_at": stamp(),
        "requests": count["requests"],
        "pages": pages,
        "items": items if pagination else None,
    }
    atomic_save(output, packet)
    return {
        "status": "READ_COMPLETE",
        "operation": name,
        "requests": count["requests"],
        "output": str(Path(output).resolve()),
        "items": len(items) if pagination else None,
    }


def post_body(operation, payload, raw):
    """默认原始 JSON 字节直传；显式映射只调整字段结构，不改标题或正文文字。"""
    if not isinstance(payload, dict):
        raise SyncError("PAYLOAD_OBJECT_REQUIRED")
    for path in operation.get("required_payload_fields", []):
        at(payload, path)
    for path in operation["ownership_fields"].values():
        at(payload, path)
    if "body_mapping" not in operation:
        return raw
    if any(
        path not in operation["body_mapping"].values()
        for path in operation["ownership_fields"].values()
    ):
        raise SyncError("OWNERSHIP_FIELDS_OMITTED_FROM_BODY_MAPPING")
    body = {target: at(payload, source) for target, source in operation["body_mapping"].items()}
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def verify_approval(approval, name, target, raw, body, journal):
    """审批只作显式授权凭证核对；授权必须由当前对话中的真实人工确认形成。"""
    if (
        not isinstance(approval, dict)
        or approval.get("confirmed") is not True
        or not isinstance(approval.get("approval_id"), str)
        or not approval["approval_id"]
    ):
        raise SyncError("CURRENT_HUMAN_APPROVAL_REQUIRED")
    expected = {
        "operation": name,
        "method": "POST",
        "target": target,
        "payload_sha256": digest(raw),
        "body_sha256": digest(body),
        "journal": str(Path(journal).resolve()),
    }
    if any(approval.get(key) != value for key, value in expected.items()):
        raise SyncError("APPROVAL_TARGET_OR_BODY_MISMATCH")


def readback(config, operation, payload, response, request):
    """按已配置 GET 回读和字段匹配核对提交；缺少定位信息时保持未核实。"""
    back = operation.get("readback")
    if not back:
        return False, "READBACK_NOT_CONFIGURED"
    try:
        bindings = {}
        for name, rule in back.get("bindings", {}).items():
            if isinstance(rule, dict) and set(rule) == {"payload_path"}:
                bindings[name] = at(payload, rule["payload_path"])
            elif isinstance(rule, dict) and set(rule) == {"response_path"}:
                bindings[name] = at(response, rule["response_path"])
            else:
                raise SyncError("INVALID_READBACK_BINDING")
        get = operation_named(config, back["operation"], "GET")
        actual = request("GET", target_url(config, get, bindings=bindings))
        if "unique_items_path" in back:
            matches = at(actual, back["unique_items_path"])
            if not isinstance(matches, list) or len(matches) != 1:
                return False, "READBACK_NOT_UNIQUE"
            actual = matches[0]
        for match in back["matches"]:
            if at(actual, match["response_path"]) != at(payload, match["payload_path"]):
                return False, "READBACK_FIELDS_DIFFER"
        return True, "READBACK_MATCHED"
    except (SyncError, KeyError, TypeError):
        return False, "READBACK_UNAVAILABLE"


def submit(config, name, payload_file, approval_file, journal, *, transport=http_transport):
    """先核对审批并持久化 armed，再单次 POST；任何已存在账本都禁止重发。"""
    validate_config(config)
    operation = operation_named(config, name, "POST")
    payload, raw = read_json(payload_file)
    approval, _ = read_json(approval_file)
    target = target_url(config, operation)
    body = post_body(operation, payload, raw)
    verify_approval(approval, name, target, raw, body, journal)
    with journal_lock(journal):
        if Path(journal).exists():
            raise SyncError("EXISTING_SUBMISSION_NEVER_REPLAY_USE_RECONCILE")
        record = {
            "schema": 1,
            "status": "armed",
            "operation": name,
            "approval_id": approval["approval_id"],
            "target": target,
            "payload_file": str(Path(payload_file).resolve()),
            "payload_sha256": digest(raw),
            "body_sha256": digest(body),
            "config_sha256": digest(json.dumps(config, sort_keys=True).encode()),
            "created_at": stamp(),
            "requests": 0,
        }
        atomic_save(journal, record)
        count = {"requests": 0}
        try:
            request, count = session(config, transport)
            response = request("POST", target, body)
        except SyncError:
            record.update(
                status="unknown",
                error_type="SUBMISSION_RESULT_UNKNOWN",
                requests=count["requests"],
                updated_at=stamp(),
            )
            atomic_save(journal, record)
            return {
                "status": "unknown",
                "operation": name,
                "journal": str(Path(journal).resolve()),
                "error_type": "SUBMISSION_RESULT_UNKNOWN",
                "replayed": False,
            }
        record.update(
            status="submitted_unverified",
            response=response,
            requests=count["requests"],
            updated_at=stamp(),
        )
        atomic_save(journal, record)
        confirmed, reason = readback(config, operation, payload, response, request)
        record.update(
            status="confirmed" if confirmed else "submitted_unverified",
            readback=reason,
            requests=count["requests"],
            updated_at=stamp(),
        )
        atomic_save(journal, record)
        return {
            "status": record["status"],
            "operation": name,
            "requests": count["requests"],
            "journal": str(Path(journal).resolve()),
            "readback": reason,
            "replayed": False,
        }


def reconcile(config, name, journal, *, transport=http_transport):
    """对原账本仅做 GET 核查，绝不重新 POST；输入或契约变更则停止。"""
    validate_config(config)
    operation = operation_named(config, name, "POST")
    with journal_lock(journal):
        record, _ = read_json(journal, limit=MAX_OUTPUT)
        if record.get("operation") != name or record.get("config_sha256") != digest(
            json.dumps(config, sort_keys=True).encode()
        ):
            raise SyncError("RECONCILE_CONTEXT_CHANGED")
        payload, raw = read_json(record["payload_file"])
        if record.get("payload_sha256") != digest(raw):
            raise SyncError("RECONCILE_PAYLOAD_CHANGED")
        request, count = session(config, transport)
        confirmed, reason = readback(config, operation, payload, record.get("response"), request)
        previous = record["status"]
        if confirmed:
            record["status"] = "confirmed"
        record.update(readback=reason, previous_status=previous, updated_at=stamp())
        atomic_save(journal, record)
        return {
            "status": record["status"],
            "operation": name,
            "requests": count["requests"],
            "journal": str(Path(journal).resolve()),
            "readback": reason,
            "replayed": False,
        }


def main(argv=None):
    """只读检查是默认；读、提交与核查均须显式选择操作及接收方配置。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--read", metavar="OPERATION")
    mode.add_argument("--submit", metavar="OPERATION")
    mode.add_argument("--reconcile", metavar="OPERATION")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--payload", type=Path)
    parser.add_argument("--approval", type=Path)
    parser.add_argument("--journal", type=Path)
    args = parser.parse_args(argv)
    try:
        config, _ = read_json(args.config)
        validate_config(config)
        if args.read:
            if not args.output:
                raise SyncError("READ_OUTPUT_REQUIRED")
            if args.output.resolve() == args.config.resolve():
                raise SyncError("OUTPUT_CANNOT_REPLACE_CONFIG_FILE")
            result = read_context(config, args.read, args.output)
        elif args.submit:
            if not all((args.payload, args.approval, args.journal)):
                raise SyncError("PAYLOAD_APPROVAL_JOURNAL_REQUIRED")
            result = submit(config, args.submit, args.payload, args.approval, args.journal)
        elif args.reconcile:
            if not args.journal:
                raise SyncError("RECONCILE_JOURNAL_REQUIRED")
            result = reconcile(config, args.reconcile, args.journal)
        else:
            result = {"status": "CONFIG_READY", "requests": 0, "credential_content_read": False}
    except (SyncError, OSError, KeyError, TypeError) as error:
        # 只输出本工具声明的稳定错误码；不携带 payload、HTTP正文、Token或认证头。
        code = str(error) if isinstance(error, SyncError) else "LOCAL_OPERATION_FAILED"
        result = {
            "status": "NEEDS_CONFIGURATION" if code == "NEEDS_CONFIGURATION" else "STOPPED",
            "error_type": code,
            "requests_retried": 0,
        }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return (
        0
        if result["status"]
        in {"CONFIG_READY", "READ_COMPLETE", "confirmed", "submitted_unverified"}
        else 2
    )


if __name__ == "__main__":
    raise SystemExit(main())
