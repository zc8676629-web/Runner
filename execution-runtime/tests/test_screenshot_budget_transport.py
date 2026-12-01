"""截图预算沿现有异步RPC传递，不连接浏览器。"""

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from runner_core.evidence import request_screenshot


@pytest.mark.parametrize(
    "scope", [None, {"pool_id": "p", "task_id": "t", "target_id": "a", "lease_id": "l"}]
)
@pytest.mark.parametrize("budget", [None, 3000])
def test_request_sends_optional_shared_clock_deadline_without_waiting_for_pixels(
    tmp_path, budget, scope
):
    state = tmp_path / "session.json"
    state.write_text(json.dumps({"port": 1, "token": "fixture"}))
    adapter = SimpleNamespace(state_file=state, header="x-fixture", plan={"project_id": "fixture"})
    adapter.task_scope = scope
    seen, ready = [], threading.Event()

    def rpc(request, **_):
        payload = json.loads(request.data)
        assert payload.get("task_scope") == scope
        seen.append(payload["args"])
        ready.set()
        return {"accepted": True, "status": "pending"}

    before = int(time.time() * 1000)
    with patch("runner_core.evidence.read_rpc_json", side_effect=rpc):
        result = request_screenshot(
            adapter, tmp_path, {"phase": "before"}, "https://fixture.test", timeout_ms=budget
        )
        assert result["status"] == "request_pending"
        assert ready.wait(1)
    # ACK处理后再等本地记录收尾，避免测试目录清理与真实异步写盘竞争。
    until = time.monotonic() + 1
    while json.loads(Path(result["problem_record"]).read_text())["status"] == "request_pending":
        assert time.monotonic() < until
        time.sleep(0.001)
    args = seen[0]
    if budget is None:
        assert "captureTimeoutMs" not in args and "captureDeadlineMs" not in args
    else:
        assert args["captureTimeoutMs"] == 3000
        assert before + 3000 <= args["captureDeadlineMs"] <= int(time.time() * 1000) + 3000
    with pytest.raises(ValueError, match="INVALID_SCREENSHOT_TIMEOUT"):
        request_screenshot(adapter, tmp_path, {}, "https://fixture.test", timeout_ms=0)
