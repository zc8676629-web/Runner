"""公共逐步证据策略回归；内存页面与本地回执，不连接浏览器或模型。"""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from runner_core.engine import Blocked, Engine, atomic_json
from runner_core.evidence import validate_evidence_policy


class Adapter:
    """仅返回固定观察并记录派发次数。"""

    def __init__(self, observations):
        self.observations = iter(observations)
        self.calls = 0

    def observe(self, *_):
        return next(self.observations)

    def execute(self, *_):
        self.calls += 1
        return {"dispatched": True, "fixture": "native"}


def observation(after=False, text="before", identity_ok=True):
    return {
        "identity_ok": identity_ok,
        "ready": True,
        "after": after,
        "url": "https://fixture.test/project",
        "token": "fresh-ticket",
        "page": {"title": "fixture", "text": text},
        "candidates": [{"id": "candidate", "label": "继续", "kind": "click"}],
        "facts": {"shown": text},
    }


def plan(policy=True, screenshot="off", op="click"):
    value = {
        "project_id": "fixture",
        "poll_ms": 200,
        "inputs": {"fixed": "原值", "api_key": "fixture-secret"},
        "steps": [{"id": "unsafe/../step", "op": op, "after": "changed", "timeout_ms": 1000}],
    }
    if policy:
        value["evidence_policy"] = {"version": 1, "snapshots": "step", "screenshots": screenshot}
    return value


def run_engine(tmp_path, observations, **options):
    adapter = Adapter(observations)
    engine = Engine(plan(**options), adapter, lambda **_: None, tmp_path / "state.json")
    engine.run()
    return engine, adapter


def test_default_legacy_plan_does_not_request_or_create_step_evidence(tmp_path):
    with patch("runner_core.evidence.request_screenshot") as request:
        engine, adapter = run_engine(tmp_path, [observation(), observation(True)], policy=False)
    assert engine.state["status"] == "completed"
    assert adapter.calls == 1
    assert not (tmp_path / "evidence").exists()
    request.assert_not_called()


def test_every_step_has_distinct_before_after_json_with_receipt_and_redacted_inputs(tmp_path):
    engine, adapter = run_engine(tmp_path, [observation(), observation(True, "after")])
    summary = json.loads((tmp_path / "evidence/summary.json").read_text())
    item = summary["steps"]["unsafe/../step"]
    before = json.loads(Path(item["before"]["snapshot"]).read_text())
    after = json.loads(Path(item["after"]["snapshot"]).read_text())
    assert before["boundary"] == "before_dispatch"
    assert before["observation"]["page"]["text"] == "before"
    assert after["observation"]["page"]["text"] == "after"
    assert after["dispatch"]["receipt"]["dispatched"] is True
    assert after["inputs"] == {"fixed": "原值", "api_key": "[REDACTED]"}
    assert Path(item["before"]["snapshot"]).is_relative_to(tmp_path / "evidence/steps")
    assert summary["image_counts"]["not_requested"] == 2
    assert adapter.calls == 1
    assert engine.state["status"] == "completed"


def test_wait_steps_keep_initial_and_verified_observations_without_native_input(tmp_path):
    _, adapter = run_engine(tmp_path, [observation(True, "already ready")], op="wait")
    summary = json.loads((tmp_path / "evidence/summary.json").read_text())
    assert set(summary["steps"]["unsafe/../step"]) == {"before", "after"}
    assert adapter.calls == 0


def test_sensitive_view_keeps_json_but_withholds_required_picture(tmp_path):
    from runner_core.evidence import StepEvidence

    route = plan(screenshot="before_after_required")
    evidence = StepEvidence(route, Adapter([]), tmp_path)
    snapshot = {**observation(True), "screenshot_sensitive": True}
    with patch("runner_core.evidence.request_screenshot") as screenshot:
        evidence.capture(route["steps"][0], "after", snapshot, {}, boundary="postcondition_verified")
    screenshot.assert_not_called()
    after = evidence.entries["unsafe/../step"]["after"]
    assert after["screenshot_withheld"] == "private_view"
    assert Path(after["snapshot"]).is_file()


def test_identity_block_preserves_last_observation_and_never_dispatches(tmp_path):
    adapter = Adapter([observation(identity_ok=False, text="other object")])
    engine = Engine(plan(), adapter, lambda **_: None, tmp_path / "state.json")
    with pytest.raises(Blocked, match="IDENTITY_CHANGED"):
        engine.run()
    summary = json.loads((tmp_path / "evidence/summary.json").read_text())
    blocked = json.loads(
        Path(summary["steps"]["unsafe/../step"]["blocked"]["snapshot"]).read_text()
    )
    assert blocked["observation"]["page"]["text"] == "other object"
    assert summary["run_status"] == "blocked"
    assert adapter.calls == 0


def test_pending_images_do_not_delay_or_claim_capture_and_terminal_metadata_is_reconciled(tmp_path):
    reports = []

    def request(_adapter, run_dir, problem, expected_url, *, timeout_ms=None):
        index = len(reports)
        report, image, metadata = (
            Path(run_dir) / f"{index}{suffix}" for suffix in (".json", ".jpg", ".jpg.json")
        )
        atomic_json(
            report, {"status": "queued", "ack": {"accepted": True, "metadata": str(metadata)}}
        )
        reports.append((report, image, metadata))
        assert problem["boundary"] in {"before_dispatch", "postcondition_verified"}
        assert expected_url == "https://fixture.test/project"
        return {"problem_record": str(report), "image": str(image), "status": "request_pending"}

    with patch("runner_core.evidence.request_screenshot", side_effect=request):
        engine, adapter = run_engine(
            tmp_path, [observation(), observation(True)], screenshot="before_after"
        )
    assert adapter.calls == 1
    summary = json.loads((tmp_path / "evidence/summary.json").read_text())
    assert summary["image_counts"] == {
        "captured": 0,
        "pending": 2,
        "missing": 0,
        "not_requested": 0,
    }
    reports[0][1].write_bytes(b"fixture-public-queue-validated-image")
    atomic_json(reports[0][2], {"status": "captured"})
    atomic_json(reports[1][2], {"status": "capture_timeout"})
    engine.step_evidence.refresh_summary()
    summary = json.loads((tmp_path / "evidence/summary.json").read_text())
    assert summary["image_counts"]["captured"] == 1
    assert summary["image_counts"]["missing"] == 1


def test_busy_or_unsupported_screenshot_channel_is_missing_without_blocking_action(tmp_path):
    with patch(
        "runner_core.evidence.request_screenshot",
        return_value={"status": "missing", "reason": "dropped_busy"},
    ):
        engine, adapter = run_engine(
            tmp_path, [observation(), observation(True)], screenshot="before_after"
        )
    assert engine.state["status"] == "completed"
    assert adapter.calls == 1
    summary = json.loads((tmp_path / "evidence/summary.json").read_text())
    assert summary["image_counts"]["missing"] == 2


@pytest.mark.parametrize(
    "policy", [{}, {"version": 2}, {"version": 1, "snapshots": "step", "screenshots": "sync"}]
)
def test_unknown_policy_is_rejected_before_execution(policy):
    with pytest.raises(ValueError, match="INVALID_STEP_EVIDENCE_POLICY"):
        validate_evidence_policy(policy)


def required_request_factory(
    *, fail_phase=None, captured_url="https://fixture.test/project", only_expected=False
):
    """模拟公共截图队列的终态，不构造新的截图引擎。"""
    calls = []

    def request(_adapter, run_dir, problem, expected_url, *, timeout_ms=None):
        assert timeout_ms == 3000
        number = len(calls)
        calls.append(problem)
        file = Path(run_dir) / f"required-{number}.jpg"
        metadata = file.with_suffix(".jpg.json")
        report = file.with_suffix(".request.json")
        file.parent.mkdir(parents=True, exist_ok=True)
        if problem["phase"] == fail_phase:
            value = {"status": "dropped_busy", "reason": "dropped_busy"}
        else:
            file.write_bytes(b"fixture-public-queue-image")
            value = {"status": "captured", "expectedUrl": expected_url}
            if not only_expected:
                value["capturedUrl"] = captured_url
        atomic_json(metadata, value)
        atomic_json(
            report, {"status": "queued", "ack": {"accepted": True, "metadata": str(metadata)}}
        )
        return {"problem_record": str(report), "image": str(file), "status": "request_pending"}

    return request, calls


def test_required_policy_default_timeout_and_before_failure_forbids_business_dispatch(tmp_path):
    from runner_core.evidence import RequiredStepEvidenceError

    policy = validate_evidence_policy(
        {"version": 1, "snapshots": "step", "screenshots": "before_after_required"}
    )
    assert policy["image_timeout_ms"] == 3000
    request, _ = required_request_factory(fail_phase="before")
    adapter = Adapter([observation(), observation(True)])
    engine = Engine(
        plan(screenshot="before_after_required"), adapter, lambda **_: None, tmp_path / "state.json"
    )
    with patch("runner_core.evidence.request_screenshot", side_effect=request):
        with pytest.raises(RequiredStepEvidenceError) as caught:
            engine.run()
    assert caught.value.phase == "before"
    assert caught.value.dispatched is False
    assert adapter.calls == 0


def test_required_success_only_accepts_image_with_actual_captured_url(tmp_path):
    request, calls = required_request_factory()
    with patch("runner_core.evidence.request_screenshot", side_effect=request):
        engine, adapter = run_engine(
            tmp_path, [observation(), observation(True)], screenshot="before_after_required"
        )
    assert adapter.calls == 1
    assert [c["boundary"] for c in calls] == ["before_dispatch", "postcondition_verified"]
    summary = json.loads((tmp_path / "evidence/summary.json").read_text())
    assert summary["image_counts"]["captured"] == 2
    assert engine.state["actions"]["unsafe/../step"]["status"] == "verified"


@pytest.mark.parametrize(
    "only_expected,url", [(True, "https://fixture.test/project"), (False, "https://other.test/")]
)
def test_required_rejects_declared_url_without_actual_url_or_changed_page(
    tmp_path, only_expected, url
):
    from runner_core.evidence import RequiredStepEvidenceError

    request, _ = required_request_factory(only_expected=only_expected, captured_url=url)
    adapter = Adapter([observation()])
    engine = Engine(
        plan(screenshot="before_after_required"), adapter, lambda **_: None, tmp_path / "state.json"
    )
    with patch("runner_core.evidence.request_screenshot", side_effect=request):
        with pytest.raises(RequiredStepEvidenceError, match="captured_url_mismatch_or_missing"):
            engine.run()
    assert adapter.calls == 0


def test_required_after_failure_preserves_business_verification_and_recovery_uses_new_image(
    tmp_path,
):
    from runner_core.evidence import RequiredStepEvidenceError

    request, _ = required_request_factory(fail_phase="after")
    adapter = Adapter([observation(), observation(True)])
    engine = Engine(
        plan(screenshot="before_after_required"), adapter, lambda **_: None, tmp_path / "state.json"
    )
    with patch("runner_core.evidence.request_screenshot", side_effect=request):
        with pytest.raises(RequiredStepEvidenceError) as caught:
            engine.run()
    assert caught.value.business_verified is True
    assert engine.state["actions"]["unsafe/../step"]["status"] == "verified"
    assert adapter.calls == 1
    old = engine.step_evidence.entries["unsafe/../step"]["after"]
    with pytest.raises(RequiredStepEvidenceError, match="requires_recovery"):
        engine.step_evidence.capture(
            engine.plan["steps"][0],
            "after",
            observation(True),
            engine.state,
            boundary="postcondition_verified",
        )
    good, calls = required_request_factory()
    with patch("runner_core.evidence.request_screenshot", side_effect=good):
        recovered = engine.step_evidence.recover_after(
            engine.plan["steps"][0], observation(True), engine.state
        )
    assert recovered["snapshot"] != old["snapshot"]
    assert recovered["screenshot"]["image"] != old["screenshot"]["image"]
    assert recovered["boundary"] == "evidence_recovery"
    assert calls[0]["boundary"] == "evidence_recovery"
    assert old in engine.step_evidence.entries["unsafe/../step"]["previous_captures"]
    assert adapter.calls == 1
    with patch("runner_core.evidence.request_screenshot") as no_capture:
        changed = {**observation(True), "url": "https://fixture.test/other"}
        with pytest.raises(RequiredStepEvidenceError, match="context_mismatch"):
            engine.step_evidence.recover_after(engine.plan["steps"][0], changed, engine.state)
    no_capture.assert_not_called()


def test_required_pending_timeout_is_bounded_and_late_image_does_not_erase_failure(tmp_path):
    from runner_core.evidence import RequiredStepEvidenceError, StepEvidence

    route = plan(screenshot="before_after_required")
    route["evidence_policy"]["image_timeout_ms"] = 10
    evidence = StepEvidence(route, Adapter([]), tmp_path)
    with patch(
        "runner_core.evidence.request_screenshot", return_value={"status": "request_pending"}
    ):
        with pytest.raises(RequiredStepEvidenceError, match="required_image_timeout"):
            evidence.capture(
                route["steps"][0], "before", observation(), {}, boundary="before_dispatch"
            )
    assert evidence.entries["unsafe/../step"]["before"]["required_image_status"] == "failed"
    assert evidence.entries["unsafe/../step"]["before"]["image_status"] == "missing"


def test_required_waits_for_existing_queue_metadata_before_execute_without_agent_turns(tmp_path):
    import threading

    ready = threading.Event()
    workers = []

    def request(_adapter, run_dir, problem, expected_url, *, timeout_ms=None):
        image = Path(run_dir) / (problem["phase"] + "-delayed.jpg")
        metadata = image.with_suffix(".jpg.json")
        report = image.with_suffix(".request.json")
        atomic_json(
            report, {"status": "queued", "ack": {"accepted": True, "metadata": str(metadata)}}
        )

        def complete():
            image.write_bytes(b"queue-image")
            atomic_json(metadata, {"status": "captured", "capturedUrl": expected_url})
            if problem["phase"] == "before":
                ready.set()

        worker = threading.Timer(0.01, complete)
        worker.start()
        workers.append(worker)
        return {"problem_record": str(report), "image": str(image), "status": "request_pending"}

    adapter = Adapter([observation(), observation(True)])
    original = adapter.execute

    def execute(*args):
        assert ready.is_set(), "不得在before图片尚未捕获时派发业务操作"
        return original(*args)

    adapter.execute = execute
    route = plan(screenshot="before_after_required")
    route["evidence_policy"]["image_timeout_ms"] = 500
    engine = Engine(route, adapter, lambda **_: None, tmp_path / "state.json")
    with patch("runner_core.evidence.request_screenshot", side_effect=request):
        engine.run()
    for worker in workers:
        worker.join()
    assert adapter.calls == 1
    assert engine.state["status"] == "completed"
    summary = json.loads((tmp_path / "evidence/summary.json").read_text())
    assert summary["image_counts"]["captured"] == 2


@pytest.mark.parametrize("timeout", [0, -1, 30001, True, "3000"])
def test_required_timeout_configuration_is_finite_and_explicit(timeout):
    with pytest.raises(ValueError, match="INVALID_STEP_EVIDENCE_POLICY"):
        validate_evidence_policy(
            {
                "version": 1,
                "snapshots": "step",
                "screenshots": "before_after_required",
                "image_timeout_ms": timeout,
            }
        )


def test_workbench_default_after_capture_is_optional_and_scoped(tmp_path):
    with patch(
        "runner_core.evidence.request_screenshot",
        return_value={"status": "missing"},
    ) as request:
        engine, adapter = run_engine(
            tmp_path, [observation(), observation(True)], screenshot="workbench"
        )
    assert engine.state["status"] == "completed"
    assert adapter.calls == 1
    assert request.call_count == 1
    assert request.call_args.args[2]["phase"] == "after"
    assert request.call_args.kwargs == {"timeout_ms": 2500, "temporary": True}
