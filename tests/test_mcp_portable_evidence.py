"""共享MCP证据存储与同源导航的离线边界回归，不连接浏览器。"""

import base64
import importlib.util
import json
import queue
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "execution-runtime"))
from runner_core.mcp_session import McpSessionBroker  # noqa: E402 - 先定位共享运行目录


def broker(tmp_path, **kwargs):
    result = McpSessionBroker(
        "https://fixture.test/a",
        "original-target",
        evidence_root=tmp_path,
        command_timeout=10,
        **kwargs,
    )
    result.hello({"url": result.url, "target_id": result.target_id})
    return result


def request(b, file):
    return b.dispatch(
        "screenshot_async",
        {"file": str(file), "event": "step-1", "expectedUrl": b.url, "match": b.url},
    )


def test_screenshot_ack_precedes_any_claim_capture_or_file_creation(tmp_path):
    b = broker(tmp_path)
    start = time.monotonic()
    receipt = request(b, tmp_path / "step.jpg")
    assert time.monotonic() - start < 0.5
    assert receipt["accepted"] is True
    assert not (tmp_path / "step.jpg").exists()
    assert b.pending.qsize() == 1
    command = b.next_command(b.target_id)["command"]
    assert command["op"] == "screenshot_async"
    assert command["id"] == receipt["id"]


def test_only_registered_paths_and_corresponding_atomic_renames_are_writable(tmp_path):
    b = broker(tmp_path)
    image = tmp_path / "nested" / "step.jpg"
    with pytest.raises(ValueError, match="OUTSIDE_ROOT"):
        b.evidence_storage({"operation": "write", "file": str(image), "data": "not registered"})
    request(b, image)
    b.evidence_storage(
        {"operation": "write", "file": str(image) + ".json.tmp", "data": '{"status":"pending"}'}
    )
    b.evidence_storage(
        {"operation": "rename", "file": str(image) + ".json.tmp", "target": str(image) + ".json"}
    )
    assert json.loads(Path(str(image) + ".json").read_text())["status"] == "pending"
    with pytest.raises(ValueError, match="RENAME_MISMATCH"):
        b.evidence_storage(
            {"operation": "rename", "file": str(image) + ".json", "target": str(image)}
        )
    for outside in [
        tmp_path / ".." / "escaped.jpg",
        tmp_path.with_name(tmp_path.name + "-sibling") / "step.jpg",
    ]:
        with pytest.raises(ValueError, match="OUTSIDE_ROOT"):
            request(b, outside)
    with pytest.raises(ValueError, match="OUTSIDE_ROOT"):
        b.evidence_storage(
            {"operation": "write", "file": str(tmp_path / "unregistered.jpg"), "data": "bad"}
        )


def test_rejected_full_queue_does_not_grant_file_write_permission(tmp_path):
    b = broker(tmp_path)
    b.pending = queue.Queue(maxsize=1)
    request(b, tmp_path / "accepted.jpg")
    rejected = tmp_path / "rejected.jpg"
    assert request(b, rejected)["accepted"] is False
    with pytest.raises(ValueError, match="OUTSIDE_ROOT"):
        b.evidence_storage({"operation": "write", "file": str(rejected), "data": "must not save"})
    b.evidence_storage(
        {
            "operation": "write",
            "file": str(tmp_path / "accepted.jpg.tmp"),
            "data": "existing accepted permission",
        }
    )


def test_symlink_escape_is_rejected_even_after_filename_registration(tmp_path):
    b = broker(tmp_path)
    directory = tmp_path / "images"
    directory.mkdir()
    image = directory / "step.jpg"
    request(b, image)
    directory.rmdir()
    outside = tmp_path.parent / (tmp_path.name + "-outside")
    outside.mkdir()
    directory.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="OUTSIDE_ROOT"):
        b.evidence_storage({"operation": "write", "file": str(image), "data": "bad"})


def test_same_origin_is_optional_and_does_not_allow_credentials_or_other_origins(tmp_path):
    strict = broker(tmp_path / "strict")
    assert not strict.accepts_url("https://fixture.test/b")
    flexible = broker(tmp_path / "flexible", allow_same_origin_navigation=True)
    assert flexible.accepts_url("https://fixture.test/b?tab=history")
    for url in [
        "https://fixture.test.evil/b",
        "http://fixture.test/b",
        "https://fixture.test:444/b",
        "https://user@fixture.test/b",
    ]:
        assert not flexible.accepts_url(url)
    assert flexible.accepts_match("https://fixture.test")
    assert not flexible.accepts_match("https://fixture.test/not-observed")


def test_default_transport_still_reports_missing_screenshot_capability():
    b = McpSessionBroker("https://fixture.test/a", "target")
    assert b.dispatch("screenshot_async", {}) == {
        "accepted": False,
        "status": "missing_transport_capability",
    }


def test_generated_pump_injects_shared_screenshot_factories_without_connecting():
    spec = importlib.util.spec_from_file_location("portable_mcp_cli", ROOT / "tools/mcp_session.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source = module.pump_source(
        {
            "url": "https://fixture.test/a",
            "target_id": "fixture",
            "evidence_root": "/receiver/evidence",
        }
    )
    assert "function createScreenshotQueue(" in source
    assert "function createEvidenceCapture(" in source
    assert "createScreenshotQueue, createEvidenceCapture" in source
    assert "connectOverCDP(" not in source


def test_generated_pump_is_valid_function_and_embeds_current_cleanup_guard():
    """当前交接实现含模块导入，MCP 函数仍须可解析并保留完整清理护栏。"""
    import json
    import subprocess

    spec = importlib.util.spec_from_file_location(
        "portable_mcp_syntax", ROOT / "tools/mcp_session.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source = module.pump_source({"url": "https://fixture.test/a", "target_id": "fixture"})
    guard = (ROOT / "execution-runtime/runner_core/entry_guard_page.js").read_text()
    assert json.dumps(guard, ensure_ascii=False) in source
    assert "import.meta" not in source
    result = subprocess.run(
        ["node", "-e", "new Function('return (' + require('fs').readFileSync(0, 'utf8') + ')')"],
        input=source,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_generated_pump_rejects_changed_handoff_dependency(tmp_path):
    """第三方交接实现变化时应明确失败，不能生成缺少安全护栏的脚本。"""
    import shutil

    spec = importlib.util.spec_from_file_location(
        "portable_mcp_changed", ROOT / "tools/mcp_session.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source = ROOT / "execution-runtime"
    target = tmp_path / "execution-runtime"
    target.mkdir()
    for name in (
        "native-action.mjs",
        "mcp-session-pump.mjs",
        "chrome-download-policy.mjs",
        "screenshot_queue.mjs",
        "evidence_capture.mjs",
        "page_handoff.mjs",
    ):
        shutil.copy(source / name, target / name)
    handoff = target / "page_handoff.mjs"
    handoff.write_text(handoff.read_text().replace("import fs from 'node:fs/promises';", ""))
    module.ROOT = tmp_path
    with pytest.raises(ValueError, match="MCP_PAGE_HANDOFF_GUARD_CONTRACT_CHANGED"):
        module.pump_source({"url": "https://fixture.test/a", "target_id": "fixture"})


def test_base64_jpeg_bytes_are_saved_without_utf8_corruption(tmp_path):
    # 真实1x1 JPEG固定fixture；生成仅发生在开发时，测试不依赖图像库。
    encoded = "/9j/wAARCAABAAEDASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9sAQwACAgICAgIDAgIDBQMDAwUGBQUFBQYIBgYGBgYICggICAgICAoKCgoKCgoKDAwMDAwMDg4ODg4PDw8PDw8PDw8P/9sAQwECAgIEBAQHBAQHEAsJCxAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQ/90ABAAB/9oADAMBAAIRAxEAPwD4vooor+Uz/fw//9k="
    image = base64.b64decode(encoded, validate=True)
    assert image[:2] == b"\xff\xd8" and image[-2:] == b"\xff\xd9"
    b = broker(tmp_path)
    target = tmp_path / "pixel.jpg"
    request(b, target)
    b.evidence_storage(
        {"operation": "write", "file": str(target) + ".tmp", "encoding": "base64", "data": encoded}
    )
    b.evidence_storage({"operation": "rename", "file": str(target) + ".tmp", "target": str(target)})
    assert target.read_bytes() == image


def test_bootstrap_is_one_time_and_invalid_nonce_cannot_take_configuration(tmp_path):
    b = broker(tmp_path)
    configuration = {
        "endpoint": "http://127.0.0.1:1",
        "url": b.url,
        "target_id": b.target_id,
        "token": b.token,
    }
    bootstrap = b.configure_bootstrap(configuration)
    for invalid in ["wrong", None, 123]:
        with pytest.raises(ValueError, match="BOOTSTRAP_DENIED"):
            b.take_bootstrap({"nonce": invalid})
    assert b.take_bootstrap({"nonce": bootstrap["nonce"]}) == configuration
    with pytest.raises(ValueError, match="BOOTSTRAP_DENIED"):
        b.take_bootstrap({"nonce": bootstrap["nonce"]})


def test_bootstrap_generated_source_does_not_embed_live_session_token(tmp_path):
    spec = importlib.util.spec_from_file_location(
        "mcp_bootstrap_cli", ROOT / "tools/mcp_session.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    b = broker(tmp_path)
    config = {
        "endpoint": "http://127.0.0.1:1",
        "url": b.url,
        "target_id": b.target_id,
        "token": b.token,
    }
    bootstrap = b.configure_bootstrap(config)
    source = module.pump_source(config, bootstrap=bootstrap)
    assert b.token not in source
    assert bootstrap["nonce"] in source
    assert "/mcp/bootstrap" in source
