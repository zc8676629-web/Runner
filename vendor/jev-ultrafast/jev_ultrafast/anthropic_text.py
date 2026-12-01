"""通过兼容消息接口生成填写文字，固定关闭思考并输出受限字段。

网络错误保留安全的阶段与耗时，不将凭据或原始认证响应写出。"""

import json
import os
import time
from pathlib import Path

import httpx

# Only retry failures while establishing a connection, before a request is sent.
# Read failures and HTTP errors are returned to the user without replaying a POST.
CLIENT = httpx.Client(
    timeout=httpx.Timeout(25, connect=8, pool=3),
    transport=httpx.HTTPTransport(retries=1, trust_env=False),
    trust_env=False,
)


class TextHelperConnectionError(RuntimeError):
    """带阶段与耗时的安全连接异常，不包含认证秘密。"""

    def __init__(self, error, started):
        self.details = {
            "type": type(error).__name__,
            "phase": "connect"
            if isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout))
            else "response",
            "latency_ms": round((time.perf_counter() - started) * 1000),
            "request_replayed": False,
            "anything_typed": False,
        }
        super().__init__(
            f"Text helper connection failed ({self.details['type']}; "
            f"{self.details['latency_ms']} ms); nothing typed."
        )


def generate(context, instructions):
    """请求关闭思考的文字辅助模型并解析填写结果，连接失败时不填入内容。"""
    if os.environ.get("TEXT_MODEL_REASONING", "none") != "none":
        raise ValueError("This text helper requires TEXT_MODEL_REASONING=none.")
    config = {}
    if filename := os.environ.get("TEXT_MODEL_CONFIG_FILE"):
        config = json.loads(Path(filename).expanduser().read_text()).get("env", {})
    base = os.environ.get("TEXT_MODEL_BASE_URL", config.get("ANTHROPIC_BASE_URL", "")).rstrip("/")
    key = os.environ.get("TEXT_MODEL_API_KEY")
    if not key:
        if base != config.get("ANTHROPIC_BASE_URL", "").rstrip("/"):
            raise ValueError("Text helper credential is bound to another endpoint.")
        key = config.get("ANTHROPIC_AUTH_TOKEN")
    if not base or not key:
        raise ValueError("Text helper connection is not configured; nothing typed.")
    model = os.environ.get("TEXT_MODEL", "deepseek-flash")
    started = time.perf_counter()
    try:
        response = CLIENT.post(
            base + "/v1/messages",
            headers={
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
            },
            json={
                "model": model,
                "max_tokens": 1024,
                "thinking": {"type": "disabled"},
                "system": instructions,
                "messages": [{"role": "user", "content": json.dumps(context, ensure_ascii=False)}],
            },
        )
    except httpx.HTTPError as error:
        raise TextHelperConnectionError(error, started) from None
    if response.is_error:
        raise RuntimeError(f"Text helper returned HTTP {response.status_code}; nothing typed.")
    result = response.json()
    content = result.get("content", [])
    if (
        result.get("model") != model
        or result.get("stop_reason") != "end_turn"
        or not content
        or any(item.get("type") != "text" for item in content)
    ):
        raise RuntimeError(
            "Text helper did not return the requested text-only model response; nothing typed."
        )
    usage = result.get("usage", {})
    if any(
        usage.get(k, 0) for k in ("thinking_tokens", "reasoning_tokens", "reasoningOutputTokens")
    ):
        raise RuntimeError("Text helper returned reasoning output; nothing typed.")
    return "".join(item.get("text", "") for item in content), {
        "model": result["model"],
        "provider": "anthropic-compatible",
        "reasoning_effort": "none",
        "thinking": "disabled",
        "reasoning_output_present": False,
        "latency_ms": round((time.perf_counter() - started) * 1000),
        "usage": usage,
    }
