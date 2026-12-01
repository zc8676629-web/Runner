"""监控只读行为、心跳噪声和异常唤醒；不创建浏览器连接。"""

import importlib.util
import json
import os
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("queue_status", ROOT / "tools/queue_status.py")
STATUS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(STATUS)


def store(path, data):
    """测试也使用原子发布，避免用半文件模拟正常生产者。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data))
    temp.replace(path)


def test_missing_queue_is_not_completed():
    with tempfile.TemporaryDirectory() as temp:
        assert STATUS.snapshot(temp)["status"] == "QUEUE_NOT_FOUND"
        assert not list(Path(temp).iterdir())


def test_state_change_wakes_one_wait_without_model_polling():
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "queue.json"
        state = {"tasks": {"A": {"status": "ready"}}}
        store(path, state)

        def update():
            time.sleep(0.03)
            store(path, {"tasks": {"A": {"status": "blocked"}}})

        thread = threading.Thread(target=update)
        thread.start()
        result = STATUS.wait_for_change(temp, timeout=1, interval=0.01)
        thread.join()
        assert result["status"] == "NEEDS_ATTENTION"
        assert result["event"] == "STATE_CHANGED"
        assert result["model_calls"] == 0


def test_normal_heartbeat_time_does_not_change_cursor():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        store(
            root / "queue.json", {"tasks": {"A": {"status": "running", "child_pid": os.getpid()}}}
        )
        heartbeat = root / "runs/A/execution-heartbeat.json"
        store(heartbeat, {"pid": os.getpid(), "step": "wait", "at": "first"})
        before = STATUS.event_key(STATUS.snapshot(root))
        store(heartbeat, {"pid": os.getpid(), "step": "wait", "at": "second", "observations": 42})
        assert STATUS.event_key(STATUS.snapshot(root)) == before


def test_stale_matching_heartbeat_needs_attention():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        store(
            root / "queue.json",
            {
                "tasks": {"A": {"status": "running", "child_pid": os.getpid()}},
                "child_heartbeat_timeout_s": 5,
            },
        )
        heartbeat = root / "runs/A/execution-heartbeat.json"
        store(heartbeat, {"pid": os.getpid(), "step": "wait"})
        os.utime(heartbeat, (10, 10))
        result = STATUS.snapshot(root, now=20)
        assert result["tasks"][0]["attention"] == "HEARTBEAT_STALE"
        assert result["status"] == "NEEDS_ATTENTION"


def test_task_path_traversal_is_rejected():
    with tempfile.TemporaryDirectory() as temp:
        store(Path(temp) / "queue.json", {"tasks": {"../../outside": {"status": "running"}}})
        assert STATUS.snapshot(temp)["status"] == "QUEUE_UNSAFE_TASK_ID"


def test_timeout_is_distinct_from_completion_and_keeps_cursor():
    with tempfile.TemporaryDirectory() as temp:
        store(Path(temp) / "queue.json", {"tasks": {"A": {"status": "ready"}}})
        result = STATUS.wait_for_change(temp, timeout=0)
        assert result["status"] == "ACTIVE"
        assert result["event"] == "WAIT_EXPIRED"
        assert len(result["cursor"]) == 64


def test_malformed_queue_is_reported_not_replaced():
    with tempfile.TemporaryDirectory() as temp:
        file = Path(temp) / "queue.json"
        file.write_text("partial")
        assert STATUS.snapshot(temp)["status"] == "QUEUE_UNREADABLE_OR_PARTIAL"
        assert file.read_text() == "partial"


def test_unsealed_finished_tasks_are_drained_not_batch_completed(tmp_path):
    store(tmp_path / "queue.json", {"tasks": {"A": {"status": "completed"}}})
    assert STATUS.snapshot(tmp_path)["status"] == "DRAINED"
    store(tmp_path / "queue.json", {"sealed": True, "tasks": {"A": {"status": "completed"}}})
    assert STATUS.snapshot(tmp_path)["status"] == "COMPLETED"


def test_removed_heartbeat_during_read_does_not_crash_monitor(tmp_path, monkeypatch):
    store(
        tmp_path / "queue.json",
        {"tasks": {"A": {"status": "running", "child_pid": os.getpid()}}},
    )
    heartbeat = tmp_path / "runs/A/execution-heartbeat.json"
    store(heartbeat, {"pid": os.getpid(), "step": "wait"})
    original_stat = Path.stat

    def raced_stat(path, *args, **kwargs):
        if path == heartbeat:
            raise FileNotFoundError("heartbeat rotated")
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", raced_stat)
    result = STATUS.snapshot(tmp_path)
    assert result["status"] == "NEEDS_ATTENTION"
    assert result["tasks"][0]["attention"] == "HEARTBEAT_UNAVAILABLE"


def test_recovered_task_does_not_report_preserved_result_as_current_blocker(tmp_path):
    store(tmp_path / "queue.json", {"tasks": {"A": {"status": "running"}}})
    store(tmp_path / "runs/A/state.json", {"status": "running", "index": 6})
    store(tmp_path / "runs/A/result.json", {"status": "blocked", "reason": "TIMEOUT: old-step"})
    value = STATUS.snapshot(tmp_path)
    assert value["status"] == "ACTIVE"
    assert value["tasks"][0]["reason"] is None
    assert value["tasks"][0]["previous_failure"] == "TIMEOUT: old-step"


def test_subflow_step_changes_wake_watch_without_parent_step_change(tmp_path):
    store(
        tmp_path / "queue.json", {"tasks": {"A": {"status": "running", "child_pid": os.getpid()}}}
    )
    event_file = tmp_path / "runs/A/events.jsonl"
    event_file.parent.mkdir(parents=True)
    first = {
        "subflow": "generic-recipe",
        "subflow_id": "stage-one",
        "event": "step_verified",
        "step": "select",
        "at": "first",
        "round": 1,
    }
    event_file.write_text(json.dumps(first) + "\n")
    before = STATUS.snapshot(tmp_path)
    assert before["tasks"][0]["subflow"] == {
        "type": "generic-recipe",
        "id": "stage-one",
        "step": "select",
        "event": "step_verified",
        "at": "first",
        "round": 1,
    }
    with event_file.open("a") as stream:
        stream.write(json.dumps({**first, "step": "submit", "at": "second"}) + "\n")
    after = STATUS.wait_for_change(tmp_path, after=STATUS.event_key(before), timeout=0)
    assert after["event"] == "STATE_CHANGED"
    assert after["tasks"][0]["subflow"]["step"] == "submit"
    assert after["tasks"][0]["step"] == before["tasks"][0]["step"]


def test_subflow_scene_identity_progress_survives_large_observation_noise_with_bounded_read(
    tmp_path,
):
    path = tmp_path / "events.jsonl"
    first = {"subflow": "question-flow", "scene_id": "scene-a", "event": "completed", "at": "first"}
    path.write_text(json.dumps(first) + "\n")
    before = STATUS.subflow_progress(path)
    with path.open("a") as stream:
        stream.write(
            json.dumps({"event": "heartbeat", "subflow": "question-flow", "text": "x" * 150000})
            + "\n"
        )
        stream.write(
            json.dumps(
                {
                    "event": "wait_state_changed",
                    "subflow": "question-flow",
                    "scene_id": "scene-a",
                    "at": "noise",
                }
            )
            + "\n"
        )
    assert STATUS.subflow_progress(path) == before
    with path.open("a") as stream:
        stream.write(json.dumps({**first, "scene_id": "scene-b", "at": "second"}) + "\n")
    assert STATUS.subflow_progress(path)["id"] == "scene-b"
    assert path.stat().st_size > STATUS._SUBFLOW_TAIL_BYTES


def test_partial_subflow_json_is_not_a_progress_event_and_rotation_resets_cache(tmp_path):
    path = tmp_path / "events.jsonl"
    event = {
        "subflow_id": "id",
        "subflow_type": "fixture",
        "event": "action_receipt",
        "step": "next",
        "at": "now",
    }
    path.write_text(json.dumps(event))
    assert STATUS.subflow_progress(path) is None
    with path.open("a") as stream:
        stream.write("\n")
    assert STATUS.subflow_progress(path)["type"] == "fixture"
    path.write_text(json.dumps({"event": "heartbeat"}) + "\n")
    assert STATUS.subflow_progress(path) is None
