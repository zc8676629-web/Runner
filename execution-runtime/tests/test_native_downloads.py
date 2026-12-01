"""通用原生下载：独立文件核验、防重放和既有Runner接入；零网络和真实浏览器。"""

import copy
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from runner_core.downloads import (
    arm_download,
    observe_download,
    record_download_receipt,
    release_unmatched_download_capture,
    validate_download,
)
from runner_core.engine import Blocked


def setup(tmp_path):
    directory = tmp_path / "downloads"
    directory.mkdir()
    runtime = tmp_path / "run"
    runtime.mkdir()
    file = {"source_url": "https://media.example.test/file", "expected_bytes": 7}
    step = {
        "id": "download",
        "op": "click",
        "after": "download_ui_ready",
        "allow_preexisting": False,
        "download": {
            "version": 1,
            "mechanism": "fetch_blob_anchor",
            "filename_policy": "site",
            "directory": str(directory),
            "files": [file],
        },
    }
    capture = {"armed": True, "listener_active": True, "files": []}
    calls = []

    def evaluate(url, expr, *, timeout=12):
        calls.append(expr)
        args = json.loads(expr[expr.rfind(")(") + 2 : -1])
        if args["op"] == "install":
            capture.update(
                intent_id=args["intent_id"], page_url=url, files=[{**file, "state": "armed"}]
            )
        if args["op"] == "cancel":
            capture.update(cancelled=True, listener_active=False)
        if args["op"] == "release_unmatched":
            assert timeout == 2
            released = all(file["state"] == "armed" for file in capture["files"])
            capture["released"] = released
            if released:
                capture["listener_active"] = False
        return copy.deepcopy(capture)

    session = SimpleNamespace(
        plan={"project_id": "neutral", "steps": [step]}, run_dir=runtime, entry_guard_eval=evaluate
    )
    snap = {
        "url": "https://example.test/product",
        "after": step["after"],
        "identity_ok": True,
        "facts": {},
    }
    return session, step, snap, directory, capture, calls


def test_only_new_file_with_bound_blob_bytes_can_complete_and_unknown_is_not_replayed(tmp_path):
    session, step, snapshot, directory, capture, calls = setup(tmp_path)
    (directory / "report.csv").write_bytes(b"fixture")
    assert observe_download(session, step, copy.deepcopy(snapshot))["after"] is None
    arm_download(session, step, snapshot)
    record_download_receipt(session, step, {"dispatched": None})
    calls_before_release = len(calls)
    assert release_unmatched_download_capture(session, step) is None
    assert len(calls) == calls_before_release
    with pytest.raises(Blocked, match="ALREADY_ARMED"):
        arm_download(session, step, snapshot)
    capture.update(
        listener_active=False,
        files=[
            {
                **step["download"]["files"][0],
                "state": "anchor_clicked",
                "blob_bytes": 7,
                "download_name": "report.csv",
            }
        ],
    )
    # 同名旧文件不能冒充本次下载，Chrome原生添加的重名后缀保留。
    assert observe_download(session, step, copy.deepcopy(snapshot))["after"] is None
    (directory / "report (1).csv").write_bytes(b"fixture")
    assert observe_download(session, step, copy.deepcopy(snapshot))["after"] is None
    verified = observe_download(session, step, copy.deepcopy(snapshot))
    assert verified["after"] == step["after"]
    assert verified["facts"]["native_download"]["files"] == [
        {"name": "report (1).csv", "size": 7, "sha256": hashlib.sha256(b"fixture").hexdigest()}
    ]
    assert len(list(directory.iterdir())) == 2
    record = json.loads(next((session.run_dir / "native-downloads").glob("*.json")).read_text())
    assert record["receipt"]["dispatched"] is None and record["status"] == "verified"


def test_wait_is_limited_to_a_live_bound_transfer_after_dispatch(tmp_path):
    session, step, snapshot, _, capture, _ = setup(tmp_path)
    arm_download(session, step, snapshot)
    capture["files"][0].update(state="fetching", response_status=200)
    assert not observe_download(session, step, copy.deepcopy(snapshot))["facts"]["native_download"]["pending_transfer"]
    record_download_receipt(session, step, {"dispatched": True})
    assert observe_download(session, step, copy.deepcopy(snapshot))["facts"]["native_download"]["pending_transfer"]
    capture["files"][0].update(state="fetch_failed")
    assert not observe_download(session, step, copy.deepcopy(snapshot))["facts"]["native_download"]["pending_transfer"]
    capture.update(missing=True)
    assert not observe_download(session, step, copy.deepcopy(snapshot))["facts"]["native_download"]["pending_transfer"]


def test_unmatched_activity_is_diagnostic_and_cleaned_up_without_replaying(tmp_path):
    session, step, snapshot, _, capture, _ = setup(tmp_path)
    arm_download(session, step, snapshot)
    record_download_receipt(session, step, {"dispatched": True})
    capture["unmatched_activity"] = {"download_anchors": 1, "new_tab_anchors": 0, "window_opens": 1}
    observed = observe_download(session, step, copy.deepcopy(snapshot))
    assert observed["after"] is None
    assert observed["wait_diagnostic"]["native_download_unmatched_activity"] == capture["unmatched_activity"]
    assert not observed["facts"]["native_download"]["pending_transfer"]
    assert release_unmatched_download_capture(session, step) == {"status": "released"}
    record = json.loads(next((session.run_dir / "native-downloads").glob("*.json")).read_text())
    assert record["status"] == "dispatched"
    assert record["receipt"] == {"dispatched": True}
    assert record["capture"]["listener_active"] is False
    assert record["capture"]["files"][0]["state"] == "armed"
    assert record["capture"]["unmatched_activity"] == capture["unmatched_activity"]
    with pytest.raises(Blocked, match="ALREADY_ARMED"):
        arm_download(session, step, snapshot)


def test_cleanup_retains_proven_bound_transfer_for_late_outcome_reconciliation(tmp_path):
    session, step, snapshot, _, capture, _ = setup(tmp_path)
    arm_download(session, step, snapshot)
    record_download_receipt(session, step, {"dispatched": True})
    capture["files"][0]["state"] = "fetching"
    assert release_unmatched_download_capture(session, step) == {"status": "matched_transfer_retained"}
    assert capture["listener_active"]


def test_wrong_blob_size_fallback_ambiguous_file_and_symlink_never_pass(tmp_path):
    session, step, snapshot, directory, capture, _ = setup(tmp_path)
    arm_download(session, step, snapshot)
    capture.update(
        listener_active=False,
        files=[
            {
                **step["download"]["files"][0],
                "state": "anchor_clicked",
                "blob_bytes": 8,
                "download_name": "video.mp4",
            }
        ],
    )
    with pytest.raises(Blocked, match="SOURCE_NAME_OR_SIZE"):
        observe_download(session, step, copy.deepcopy(snapshot))
    capture["files"][0]["blob_bytes"] = 7
    (directory / "video.mp4").write_bytes(b"fixture")
    (directory / "video (1).mp4").write_bytes(b"fixture")
    with pytest.raises(Blocked, match="AMBIGUOUS"):
        observe_download(session, step, copy.deepcopy(snapshot))
    (directory / "video (1).mp4").unlink()
    (directory / "video.mp4").unlink()
    target = tmp_path / "private.mp4"
    target.write_bytes(b"fixture")
    (directory / "video.mp4").symlink_to(target)
    with pytest.raises(Blocked, match="REGULAR_FILE"):
        observe_download(session, step, copy.deepcopy(snapshot))
    capture["error"] = "DOWNLOAD_FALLBACK_BLOCKED"
    with pytest.raises(Blocked, match="FALLBACK_BLOCKED"):
        observe_download(session, step, copy.deepcopy(snapshot))


def test_parallel_same_name_downloads_are_matched_to_the_current_blob_size(tmp_path):
    session, step, snapshot, directory, capture, _ = setup(tmp_path)
    arm_download(session, step, snapshot)
    record_download_receipt(session, step, {"dispatched": True})
    capture.update(
        listener_active=False,
        files=[
            {
                **step["download"]["files"][0],
                "state": "anchor_clicked",
                "blob_bytes": 7,
                "download_name": "Onepage-V1.png",
            }
        ],
    )
    (directory / "Onepage-V1.png").write_bytes(b"other-image")
    (directory / "Onepage-V1 (1).png").write_bytes(b"fixture")
    observe_download(session, step, copy.deepcopy(snapshot))
    verified = observe_download(session, step, copy.deepcopy(snapshot))
    assert verified["facts"]["native_download"]["files"][0]["name"] == "Onepage-V1 (1).png"


def test_download_observation_keeps_original_intent_after_verified_runtime_migration(tmp_path):
    from runner_core.engine import digest

    session, step, snapshot, directory, capture, _ = setup(tmp_path)
    initial_hash = digest(session.plan)
    arm_download(session, step, snapshot)
    record_download_receipt(session, step, {"dispatched": True})
    capture.update(
        listener_active=False,
        files=[
            {
                **step["download"]["files"][0],
                "state": "anchor_clicked",
                "blob_bytes": 7,
                "download_name": "Onepage-V1.png",
            }
        ],
    )
    (directory / "Onepage-V1.png").write_bytes(b"fixture")
    session.plan = {**session.plan, "action_pin": {"version": "repaired"}}
    session.download_intent_plan_hash = initial_hash
    observe_download(session, step, copy.deepcopy(snapshot))
    verified = observe_download(session, step, copy.deepcopy(snapshot))
    assert verified["after"] == step["after"]


def test_no_dispatch_releases_own_capture_and_invalid_contracts_fail_before_native_input(tmp_path):
    session, step, snapshot, _, capture, _ = setup(tmp_path)
    validate_download(step)
    for change in [
        {"directory": "relative"},
        {"filename_policy": "rename"},
        {"files": [{"source_url": "https://user:pass@example.test/x", "expected_bytes": 7}]},
        {"files": [{"source_url": "https://example.test/x", "expected_bytes": True}]},
    ]:
        with pytest.raises(ValueError):
            validate_download({**step, "download": {**step["download"], **change}})
    arm_download(session, step, snapshot)
    record_download_receipt(session, step, {"dispatched": False})
    assert capture["listener_active"] is False
    arm_download(session, step, snapshot)


def test_existing_session_and_real_engine_dispatch_once_and_verify_actual_file(
    tmp_path, monkeypatch
):
    """真实公共Engine/ExistingSession经过同一native_act，文件就绪后才能通过。"""
    from runner_core.browser import ExistingSession
    from runner_core.engine import Engine

    prepared, step, _, directory, capture, calls = setup(tmp_path)
    identity = {
        "url": "https://example.test",
        "origin": "https://example.test",
        "project_id": "neutral",
        "platform": "Web",
        "object_id": "export-1",
    }
    plan = {
        "project_id": "neutral",
        "environment": "https://example.test",
        "start_url": "https://example.test/product",
        "inputs": {},
        "steps": [{**step, "timeout_ms": 2000}],
        "poll_ms": 200,
    }
    session = ExistingSession.__new__(ExistingSession)
    session.plan = plan
    session.run_dir = prepared.run_dir
    session.entry_guard_eval = prepared.entry_guard_eval
    session.project = SimpleNamespace(adapter=SimpleNamespace())
    session.capabilities = {"native_act"}
    session.task_scope = None
    session.origin_scope = None
    session.header = "x-fixture"
    session.state_file = tmp_path / "session.json"
    session.state_file.write_text(json.dumps({"port": 1, "token": "fixture"}))

    def request(mode, *args, **kwargs):
        if mode == "guard":
            return {"guarded": True}
        return {
            "identity_ok": True,
            "identity": identity,
            "ready": True,
            "url": plan["start_url"],
            "after": step["after"],
            "token": "fresh",
            "page": {"text": "导出结果"},
            "candidates": [
                {
                    "id": "current",
                    "node": 1,
                    "label": "下载",
                    "kind": "click",
                    "observation_token": "fresh",
                }
            ],
        }

    session.request = request
    native = []

    def rpc(req, **kwargs):
        value = json.loads(req.data)
        native.append(value)
        assert value["op"] == "native_act" and value["args"]["operation"] == "click"
        (directory / "原生文件.csv").write_bytes(b"fixture")
        capture.update(
            listener_active=False,
            files=[
                {
                    **step["download"]["files"][0],
                    "state": "anchor_clicked",
                    "blob_bytes": 7,
                    "download_name": "原生文件.csv",
                }
            ],
        )
        return {"dispatched": True, "mode": "native"}

    monkeypatch.setattr("runner_core.browser.read_rpc_json", rpc)
    now = 0

    def sleep(seconds):
        nonlocal now
        now += seconds

    engine = Engine(plan, session, None, tmp_path / "state.json", clock=lambda: now, sleep=sleep)
    engine.run()
    assert engine.state["status"] == "completed"
    assert len(native) == 1
    assert engine.state["actions"]["download"]["facts"]["native_download"]["files"][0]["size"] == 7


def test_dynamic_zip_binding_requires_explicit_write_and_same_origin(tmp_path):
    """动态ZIP来源只从本轮明确POST回执绑定，不能把打包写入藏成只读下载。"""
    _, step, _, directory, _, _ = setup(tmp_path)
    binding = {
        "url": "https://example.test/api/batch",
        "method": "POST",
        "body": {"export_ids": [22, 23]},
        "statuses": [200, 201],
        "success": {"path": "success", "equals": True},
        "fields": {"url": "data.download_url", "name": "data.file_name", "bytes": "data.file_size"},
    }
    dynamic = {
        **step,
        "effects": {"real_backend_write": True, "operation": "create"},
        "download": {**step["download"], "files": [], "response_binding": binding},
    }
    validate_download(dynamic, "https://example.test")
    with pytest.raises(ValueError, match="RESPONSE_BINDING"):
        validate_download({**dynamic, "effects": {}}, "https://example.test")
    with pytest.raises(ValueError, match="ORIGIN_MISMATCH"):
        validate_download(dynamic, "https://another.example.test")
    with pytest.raises(ValueError, match="RESPONSE_PATH"):
        validate_download(
            {
                **dynamic,
                "download": {
                    **dynamic["download"],
                    "response_binding": {
                        **binding,
                        "fields": {**binding["fields"], "url": "__proto__.url"},
                    },
                },
            },
            "https://example.test",
        )
