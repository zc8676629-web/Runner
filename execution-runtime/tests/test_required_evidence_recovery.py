"""严格证据失败的业务派发边界：不重放已核验动作，只读补采保留真实时点。"""

from pathlib import Path

import pytest

from runner_core.engine import Engine, atomic_json
from runner_core.evidence import RequiredStepEvidenceError


class Adapter:
    """单步现场，记录真实派发次数而不连接浏览器。"""

    def __init__(self):
        self.dispatched = 0
        self.url = "https://fixture.test/project"

    def observe(self, *_):
        return {
            "identity_ok": True,
            "ready": True,
            "after": bool(self.dispatched),
            "url": self.url,
            "token": "fresh",
            "page": {"text": "已完成" if self.dispatched else "待操作"},
            "candidates": [{"id": "one", "label": "继续", "kind": "click"}],
        }

    def execute(self, *_):
        self.dispatched += 1
        return {"dispatched": True}


def setup_engine(tmp_path, monkeypatch, fail_phase):
    """公共队列回执夹具：仅指定边界首次失败，后续请求产生独立文件。"""
    requests = []

    def request(adapter, run_dir, problem, expected_url, *, timeout_ms=None):
        number = len(requests)
        phase = problem["phase"]
        fail = phase == fail_phase and not any(item["failed"] for item in requests)
        requests.append({**problem, "failed": fail, "timeout_ms": timeout_ms})
        root = Path(run_dir)
        image, metadata, report = (
            root / f"fixture-{number}{s}" for s in (".jpg", ".jpg.json", ".json")
        )
        root.mkdir(parents=True, exist_ok=True)
        if not fail:
            image.write_bytes(b"public-queue-fixture")
        atomic_json(
            metadata,
            {"status": "capture_timeout" if fail else "captured", "capturedUrl": expected_url},
        )
        atomic_json(
            report, {"status": "queued", "ack": {"accepted": True, "metadata": str(metadata)}}
        )
        return {"problem_record": str(report), "image": str(image), "status": "request_pending"}

    monkeypatch.setattr("runner_core.evidence.request_screenshot", request)
    plan = {
        "project_id": "fixture",
        "evidence_policy": {
            "version": 1,
            "snapshots": "step",
            "screenshots": "before_after_required",
        },
        "steps": [{"id": "change", "op": "click", "after": "changed", "timeout_ms": 1000}],
    }
    adapter = Adapter()
    return plan, adapter, requests


def test_before_image_failure_prevents_dispatch_and_allows_fresh_attempt(tmp_path, monkeypatch):
    plan, adapter, requests = setup_engine(tmp_path, monkeypatch, "before")
    engine = Engine(plan, adapter, lambda **_: None, tmp_path / "state.json")
    with pytest.raises(RequiredStepEvidenceError):
        engine.run()
    record = engine.state["actions"]["change"]
    assert adapter.dispatched == 0
    assert record["status"] == "reobserving"
    assert record["delivery"] == "not_started"
    assert record["evidence_failure"]["dispatched"] is False
    resumed = Engine(plan, adapter, lambda **_: None, tmp_path / "state.json")
    resumed.run()
    assert adapter.dispatched == 1
    assert resumed.state["status"] == "completed"
    assert "evidence_failure" not in resumed.state["actions"]["change"]
    assert len([item for item in requests if item["phase"] == "before"]) == 2


def test_after_image_failure_preserves_verified_action_and_recovers_without_replay(
    tmp_path, monkeypatch
):
    plan, adapter, requests = setup_engine(tmp_path, monkeypatch, "after")
    engine = Engine(plan, adapter, lambda **_: None, tmp_path / "state.json")
    with pytest.raises(RequiredStepEvidenceError):
        engine.run()
    assert engine.state["actions"]["change"]["status"] == "verified"
    assert engine.state["actions"]["change"]["evidence_failure"]["business_verified"] is True
    resumed = Engine(plan, adapter, lambda **_: None, tmp_path / "state.json")
    resumed.run()
    assert adapter.dispatched == 1
    assert resumed.state["status"] == "completed"
    assert any(item["boundary"] == "evidence_recovery" for item in requests)
    assert resumed.step_evidence.entries["change"]["previous_captures"]


def test_recovery_on_changed_url_stops_and_does_not_replay_or_fabricate_history(
    tmp_path, monkeypatch
):
    plan, adapter, requests = setup_engine(tmp_path, monkeypatch, "after")
    engine = Engine(plan, adapter, lambda **_: None, tmp_path / "state.json")
    with pytest.raises(RequiredStepEvidenceError):
        engine.run()
    adapter.url += "/other"
    resumed = Engine(plan, adapter, lambda **_: None, tmp_path / "state.json")
    with pytest.raises(RequiredStepEvidenceError, match="evidence_recovery_context_mismatch"):
        resumed.run()
    assert adapter.dispatched == 1
    assert resumed.state["actions"]["change"]["status"] == "verified"
    assert not any(item["boundary"] == "evidence_recovery" for item in requests)


def test_recovery_at_same_url_in_another_target_is_rejected(tmp_path, monkeypatch):
    """另一个同URL页面不能补作原target的历史证据。"""
    import copy

    plan, adapter, requests = setup_engine(tmp_path, monkeypatch, "after")
    original_observe = adapter.observe
    adapter.target = "original"

    def observe(*args):
        snapshot = original_observe(*args)
        snapshot["page_binding"] = {
            "root_target_id": adapter.target,
            "active_target_id": adapter.target,
            "family": [{"target_id": adapter.target, "parent_target_id": None}],
        }
        return copy.deepcopy(snapshot)

    adapter.observe = observe
    engine = Engine(plan, adapter, lambda **_: None, tmp_path / "state.json")
    with pytest.raises(RequiredStepEvidenceError):
        engine.run()
    adapter.target = "unrelated-same-url"
    resumed = Engine(plan, adapter, lambda **_: None, tmp_path / "state.json")
    with pytest.raises(RequiredStepEvidenceError, match="evidence_recovery_context_mismatch"):
        resumed.run()
    assert adapter.dispatched == 1
    assert not any(item["boundary"] == "evidence_recovery" for item in requests)
