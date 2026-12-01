"""解析浏览器工作进程的本机 RPC 响应，并输出脱敏诊断。

区分传输失败、无效响应和远端错误；错误信息不泄露连接 Token。"""

import json
import re
import urllib.error
import urllib.parse
import urllib.request

from .engine import Blocked

MAX_ERROR_BYTES = 8192
MAX_ERROR_CHARS = 2048
SENSITIVE = re.compile(
    r"token|authorization|auth[_-]?key|api[_-]?key|password|passwd|secret|credential|cookie|headers?|session[_-]?id",
    re.IGNORECASE,
)
URL = re.compile(r"(?:https?://|/)[^\s\"'<>]+", re.IGNORECASE)


def request_secrets(request):
    """从本机请求头提取需要在错误信息中隐藏的认证值。"""
    result = []
    for key, value in request.header_items():
        if SENSITIVE.search(key):
            result.extend((key, str(value)))
    return tuple(result)


def clean_url(match):
    """清除 URL 中的认证信息及敏感查询值。"""
    try:
        value = urllib.parse.urlsplit(urllib.parse.unquote(match.group()))
        host = value.hostname or ("[REDACTED_HOST]" if value.scheme else "")
        if value.port:
            host += ":" + str(value.port)
        return urllib.parse.urlunsplit(
            (
                value.scheme,
                host,
                value.path,
                "[REDACTED_QUERY]" if value.query else "",
                "[REDACTED_FRAGMENT]" if value.fragment else "",
            )
        )
    except ValueError:
        return "[REDACTED_URL]"


def redact_text(value, secrets=()):
    # Known request credentials are removed even if an error echoes them under an
    # unrelated key or JSON-escapes them inside a nested string.
    """从错误文本移除连接凭据和已知秘密。"""
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        for form in {
            secret,
            urllib.parse.quote(secret, safe=""),
            json.dumps(secret)[1:-1],
        }:
            value = value.replace(form, "[REDACTED]")
    value = URL.sub(clean_url, value)
    value = re.sub(r"\bBearer\s+[^\s,;\"'}]+", "Bearer [REDACTED]", value, flags=re.IGNORECASE)
    # Also handles an incomplete JSON/plain value at the bounded-read boundary.
    value = re.sub(
        r"""(?ix)(["']?(?:[\w.-]*(?:token|authorization|api[_-]?key|password|passwd|secret|credential|cookie|session[_-]?id)[\w.-]*)["']?\s*[:=]\s*)(?:"[^"\n]*(?:"|$)|'[^'\n]*(?:'|$)|[^\s,;&}\]\n]+)""",
        r"\1[REDACTED]",
        value,
    )
    value = re.sub(
        r"(?i)\b(?:authorization|cookie|set-cookie|x-[\w-]*(?:token|key|auth))\s*:\s*[^\n]*",
        "[REDACTED_HEADER]",
        value,
    )
    return "".join(c if c >= " " or c in "\n\t" else " " for c in value)


def safe_excerpt(value, request, *, max_chars=MAX_ERROR_CHARS):
    """生成有长度上限的脱敏响应摘要。"""
    secrets = request_secrets(request)

    def clean(item, depth=0):
        if depth > 32:
            return "[REDACTED_DEPTH]"
        if isinstance(item, dict):
            return {
                key if not SENSITIVE.search(str(key)) else "[REDACTED_FIELD]": "[REDACTED]"
                if SENSITIVE.search(str(key))
                else clean(v, depth + 1)
                for key, v in item.items()
            }
        if isinstance(item, list):
            return [clean(v, depth + 1) for v in item]
        if isinstance(item, str):
            return redact_text(item, secrets)
        return item

    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            pass
    text = (
        json.dumps(clean(value), ensure_ascii=False)
        if not isinstance(value, str)
        else redact_text(value, secrets)
    )
    text = redact_text(text, secrets)
    return text[:max_chars], len(text) > max_chars


class RpcTransportError(Blocked):
    """保留请求阶段和脱敏响应证据的传输异常。"""

    def __init__(self, prefix, *, operation, http_status, body, request, truncated=False):
        if truncated and isinstance(body, bytes):
            # A bounded read can end in a prefix of an echoed credential.
            for secret in request_secrets(request):
                encoded = secret.encode()
                for size in range(min(len(encoded) - 1, len(body)), 0, -1):
                    if body.endswith(encoded[:size]):
                        body = body[:-size] + b"[REDACTED]"
                        break
        # HTTP失败不等于没有派发。只保留完整worker JSON中明确的布尔回执，绝不按状态码推断。
        self.dispatched = None
        if not truncated:
            try:
                envelope = json.loads(body) if isinstance(body, (str, bytes)) else body
                value = envelope.get("dispatched") if isinstance(envelope, dict) else None
                if type(value) is bool:
                    self.dispatched = value
            except (ValueError, TypeError, RecursionError):
                pass
        excerpt, shortened = safe_excerpt(body, request)
        self.diagnostic = {
            "operation": operation,
            "http_status": http_status,
            "body_excerpt": excerpt,
            "body_truncated": bool(truncated or shortened),
            "auth_interpretation": "not_inferred_from_outer_http_status",
        }
        super().__init__(prefix + ": " + json.dumps(self.diagnostic, ensure_ascii=False))


def worker_error(prefix, data, request, *, operation):
    """将工作进程错误包装成可追溯、无凭据泄漏的异常。"""
    return RpcTransportError(
        prefix, operation=operation, http_status=200, body=data, request=request
    )


def read_rpc_json(request, *, timeout, operation):
    """单次读取本机 RPC 响应，校验 HTTP 和 JSON 结构并保留脱敏诊断。"""
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
            request, timeout=timeout
        ) as response:
            raw = response.read()
            try:
                return json.loads(raw)
            except (ValueError, UnicodeError, RecursionError):
                raise RpcTransportError(
                    "RPC_INVALID_JSON",
                    operation=operation,
                    http_status=getattr(response, "status", 200),
                    body=raw[:MAX_ERROR_BYTES],
                    request=request,
                    truncated=len(raw) > MAX_ERROR_BYTES,
                ) from None
    except urllib.error.HTTPError as error:
        try:
            body = error.read(MAX_ERROR_BYTES + 1)
        except (OSError, ValueError):
            body = b"[response body unreadable]"
        finally:
            error.close()
        raise RpcTransportError(
            "RPC_HTTP_ERROR",
            operation=operation,
            http_status=error.code,
            body=body[:MAX_ERROR_BYTES],
            request=request,
            truncated=len(body) > MAX_ERROR_BYTES,
        ) from None

    except urllib.error.URLError as error:
        raise RpcTransportError(
            "RPC_REQUEST_FAILED",
            operation=operation,
            http_status=None,
            body=str(error.reason),
            request=request,
        ) from None


def encode_session_payload(session, payload):
    """统一产品旁路RPC编码，沿用会话租约并兼容无租约的旧单页适配器。

    产品recipe、证据和上传不得自行序列化后绕过任务绑定。真实会话始终委托
    ExistingSession的同一编码器；中性/旧适配器仅按其明确task_scope附加租约。
    """
    encoder = getattr(session, "_encode_payload", None)
    if callable(encoder):
        return encoder(payload)
    scope = getattr(session, "task_scope", None)
    return json.dumps({**payload, **({"task_scope": scope} if scope else {})}).encode()
