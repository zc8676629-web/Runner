"""离线验证浏览器传输不串任务，控制面不连接或重启浏览器。"""

import json
from unittest.mock import patch

from runner_core.browser import ExistingSession, WorkerPoolSession


def test_task_payload_never_mutates_original_and_preserves_legacy():
    session = object.__new__(ExistingSession)
    body = {"op": "eval", "args": {"match": "https://example.test/"}}
    session.task_scope = {"pool_id": "p", "task_id": "t", "target_id": "a", "lease_id": "l"}
    scoped = json.loads(session._encode_payload(body))
    assert scoped["task_scope"] == session.task_scope
    assert "task_scope" not in body
    session.task_scope = None
    assert json.loads(session._encode_payload(body)) == body


def test_pool_transport_uses_existing_worker_for_all_control_operations(tmp_path):
    session_file = tmp_path / "session.json"
    session_file.write_text(json.dumps({"port": 12345, "token": "offline-fixture"}))
    control = WorkerPoolSession(session_file)
    scope = {"pool_id": "p", "task_id": "t", "target_id": "a", "lease_id": "l"}
    captured = []

    def request(req, **kwargs):
        captured.append(json.loads(req.data))
        return {"ok": True}

    with patch("runner_core.browser.read_rpc_json", side_effect=request):
        control.configure_pool("p", ["a", "b", "c"], "https://example.test/")
        control.pool_status()
        control.acquire_task(scope)
        control.release_task(scope, completed=True)
    assert [row["op"] for row in captured] == [
        "configure_pool",
        "pool_status",
        "acquire_task",
        "release_task",
    ]
    assert captured[2]["args"] == scope
    assert captured[3]["args"] == {"task_scope": scope, "completed": True}
