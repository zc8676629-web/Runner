"""显式、单次且无重试的 Jev 连通测试。默认 --check-only 零网络。

--live 才读取本人私有 Key 文件并发送一个小 Choice。只输出成功状态、模型、
单调时钟耗时和计数，不输出提供方错误原文、响应正文或凭据。辅助模型不会自动调用。
"""

import argparse
import json
import math
import time
from pathlib import Path

from doctor import ROOT, private_key_file
from runner_core.local_config import runtime_settings

ENDPOINT = "https://api.typesafe.ai/v1/systemone"
DEFAULT_MODEL = "jev-1.13.0"


class ProbeFailure(RuntimeError):
    """可公开的固定探测错误码，严禁将提供方原文写入消息。"""


def send_once(body, key):
    """只发送一次 HTTP POST；不复用带暂态重试的模型封装。"""
    try:
        import httpx
    except ImportError:
        raise ProbeFailure("HTTPX_MISSING") from None
    with httpx.Client(timeout=20) as client:
        response = client.post(ENDPOINT, json=body, headers={"Authorization": "Bearer " + key})
        if response.is_error:
            raise ProbeFailure("PROVIDER_HTTP_ERROR")
        return response.json()


def choice_valid(response):
    """检查本次两选一回答结构与数值，避免仅 HTTP 成功就宣布模型可用。"""
    try:
        answer = response["answers"]["probe"]
        probabilities = answer["probabilities"]
        values = [*probabilities.values(), answer["confidence"]]
        return (
            answer["choice"] == "fruit"
            and set(probabilities) == {"fruit", "furniture"}
            and all(
                type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1
                for value in values
            )
            and abs(sum(probabilities.values()) - 1) < 0.02
            and probabilities["fruit"] >= max(probabilities.values()) - 1e-6
        )
    except (KeyError, TypeError, ValueError):
        return False


def probe(*, live=False, key_file=None, model=DEFAULT_MODEL, transport=None, clock=time.monotonic):
    """默认只检查文件元数据；live 使用一次 transport，任何异常均不重试。"""
    result = {
        "status": "LOCAL_CHECK",
        "model": model,
        "success": False,
        "elapsed_ms": 0,
        "model_calls": 0,
        "retries": 0,
        "browser_connections": 0,
        "credential_content_read": False,
        "auxiliary_model": "OPTIONAL_NOT_CALLED",
    }
    metadata = private_key_file(key_file)
    if not metadata["ok"]:
        result.update(status="NEEDS_LOCAL_SETUP", error_type=metadata["code"])
        return result
    if not live:
        result.update(status="LOCAL_CHECK_PASSED", success=True)
        return result
    started = clock()
    try:
        key = Path(key_file).expanduser().read_text(encoding="utf-8").strip()
        result["credential_content_read"] = True
        if not key:
            raise ProbeFailure("KEY_EMPTY")
        body = {
            "model": model,
            "state": {"item": "apple"},
            "questions": {
                "probe": {
                    "type": "choice",
                    "criteria": {
                        "fruit": "An apple is fruit",
                        "furniture": "An apple is furniture",
                    },
                    "instructions": ["Choose the category of the supplied item."],
                }
            },
        }
        if transport is None:
            try:
                import httpx  # noqa: F401 - 先检查本地依赖，不能误记一次网络请求
            except ImportError:
                raise ProbeFailure("HTTPX_MISSING") from None
        result["model_calls"] = 1
        response = (transport or send_once)(body, key)
        valid = choice_valid(response)
        result.update(status="LIVE_PASSED" if valid else "LIVE_FAILED", success=valid)
        if not result["success"]:
            result["error_type"] = "INVALID_CHOICE_RESPONSE"
    except Exception as error:
        # 外部异常可能包含认证头或提供方原文；只发布本工具定义的固定类别。
        code = str(error) if isinstance(error, ProbeFailure) else "MODEL_REQUEST_FAILED"
        if code not in {"HTTPX_MISSING", "PROVIDER_HTTP_ERROR", "KEY_EMPTY"}:
            code = "MODEL_REQUEST_FAILED"
        result.update(status="LIVE_FAILED", error_type=code)
    result["elapsed_ms"] = round(max(0, clock() - started) * 1000, 3)
    return result


def probe_auxiliary(*, live=False, config_file=None, transport=None, helper_module=None):
    """检查同一可选辅助配置；只有 --live 才生成一个很小的 JSON，不操作页面。"""
    import sys
    import tempfile

    sys.path.insert(0, str(ROOT / "execution-runtime"))
    from runner_core.auxiliary_jobs import DEFAULT_HELPER
    from runner_core.text_provider import ProviderError, generate, load_config, safe_summary

    report = {
        "status": "LOCAL_CHECK",
        "success": False,
        "model_calls": 0,
        "retries": 0,
        "browser_connections": 0,
        "credential_content_read": False,
        "elapsed_ms": 0,
        "auxiliary": True,
    }
    started = time.monotonic()
    try:
        config, _ = load_config(config_file)
        report.update(safe_summary(config))
        if not live:
            report.update(status="LOCAL_CHECK_PASSED", success=True)
            return report

        def requested(_kind):
            report["model_calls"] += 1

        schema = {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        }
        options = {
            "helper_path": DEFAULT_HELPER,
            "helper_module": helper_module,
            "on_request": requested,
            "timeout_s": config.get("timeout_s", 45),
        }
        if transport is not None:
            options["transport"] = transport
        report["credential_content_read"] = config["provider"] != "codex-subscription"
        with tempfile.TemporaryFile(mode="w+b") as diagnostics:
            output, metadata = generate(
                config,
                {"task": "Return one short ready message"},
                "Return JSON with one text field. Do not call tools.",
                schema,
                diagnostics=diagnostics,
                **options,
            )
        value = json.loads(output)
        if (
            not isinstance(value, dict)
            or set(value) != {"text"}
            or not isinstance(value["text"], str)
            or not value["text"].strip()
        ):
            raise ProviderError("AUXILIARY_INVALID_OUTPUT")
        report.update(
            status="LIVE_PASSED",
            success=True,
            reasoning_verification=metadata.get("reasoning_verification"),
        )
    except ProviderError as error:
        report.update(
            status="NOT_CONFIGURED" if error.code == "AUXILIARY_NOT_CONFIGURED" else "FAILED",
            error_type=error.code,
        )
    except Exception:
        report.update(status="FAILED", error_type="AUXILIARY_PROBE_FAILED")
    report["elapsed_ms"] = round((time.monotonic() - started) * 1000, 3)
    return report


def main(argv=None):
    """现场付费探测必须显式 --live；默认只核对本机文件元数据。"""
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check-only", action="store_true")
    modes.add_argument("--live", action="store_true")
    parser.add_argument("--key-file", type=Path)
    parser.add_argument("--auxiliary", action="store_true", help="检查显式配置的可选文字模型")
    parser.add_argument("--auxiliary-config", type=Path, help="覆盖RUNNER_AUX_CONFIG的明确本机路径")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    args = parser.parse_args(argv)
    if args.auxiliary:
        report = probe_auxiliary(live=args.live, config_file=args.auxiliary_config)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["success"] else 2
    # CLI允许当前目录的相对文件名；转绝对路径但不resolve，以保留lstat拒绝符号链接。
    key_file = args.key_file.expanduser().absolute() if args.key_file else None
    if key_file is None:
        try:
            config = json.loads((ROOT / "execution-runtime/projects/example/project.json").read_text())
            key_file = runtime_settings(ROOT, config.get("jev_runtime")).get("key_file")
        except (OSError, ValueError, AttributeError):
            pass
    report = probe(live=args.live, key_file=key_file, model=args.model)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["success"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
