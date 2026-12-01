"""验证页面先询问模型，再决定是否停住，并保存可复核的证据。"""

import json
from unittest.mock import patch

import pytest

from runner_core.engine import Blocked, Engine
from runner_core.target_judgment import review_block


def page(candidates=(), *, after=False, identity_ok=True):
    return {
        "url": "https://example.test/scheme/1?secret=private",
        "identity_ok": identity_ok,
        "ready": True,
        "after": after,
        "candidates": list(candidates),
        "page": {"text": "选项区域", "title": "现场"},
        "facts": {"access_token": "private"},
    }


class Adapter:
    def __init__(self, observations):
        self.observations = iter(observations)
        self.calls = 0

    def observe(self, *_):
        return next(self.observations)

    def execute(self, *_):
        self.calls += 1
        return {"dispatched": True}


def engine(tmp_path, observations, judge, emit=lambda *a, **kw: None, **step_overrides):
    step = {
        "id": "choose",
        "op": "click",
        "target": {"name": "继续"},
        "after": "continued",
        "allow_jev": False,
        "no_candidate_timeout_ms": 0,
        **step_overrides,
    }
    return Engine(
        {"environment": "https://example.test", "steps": [step]},
        Adapter(observations),
        lambda **_: pytest.fail("fixed target does not ask for selection"),
        tmp_path / "state.json",
        block_judge=judge,
        emit=emit,
    )


def test_model_reviews_missing_fixed_control_before_blocking(tmp_path):
    messages = []

    def judge(**params):
        state = json.loads((tmp_path / "state.json").read_text())
        assert state["status"] == "running"
        assert state["block_review"]["state"] == "awaiting_jev"
        assert list((tmp_path / "evidence").glob("jev-block-*.json"))
        assert params["evidence"]["step"]["allow_jev"] is False
        assert "private" not in json.dumps(params["evidence"])
        messages.append("model")
        return {"decision": "blocked", "model_call_count": 1}

    run = engine(tmp_path, [page(), page()], judge, lambda event, **_: messages.append(event))
    with pytest.raises(Blocked, match="NO_ACTIONABLE_TARGET"):
        run.run()
    assert messages.index("model") < messages.index("blocked")
    review = run.state["block_review"]
    assert review["state"] == "judged"
    trace = json.loads((tmp_path / "evidence/jev-block-001.json").read_text())
    assert trace["before"]["candidates"] == trace["after"]["candidates"] == []
    assert run.adapter.calls == 0


@pytest.mark.parametrize("field, reason", [
    ("contract_error", "OBSERVATION_CONTRACT"),
    ("error", "PAGE_ERROR"),
])
def test_page_diagnostic_is_reviewed_before_any_dispatch(tmp_path, field, reason):
    candidate = {"id": "current", "label": "继续", "node": 1, "kind": "click"}
    diagnostic = {**page([candidate]), field: "页面仍在更新"}
    ready = page([candidate])

    def judge(**params):
        assert params["reason"] == reason
        assert params["evidence"]["observation_issue"] == "页面仍在更新"
        return {"decision": "wait", "model_call_count": 1}

    run = engine(tmp_path, [diagnostic, ready, ready, page(after=True)], judge)
    assert run.run()["status"] == "completed"
    assert run.adapter.calls == 1


@pytest.mark.parametrize("decision", ["ready", "blocked"])
def test_fresh_control_can_continue_even_when_model_read_older_frame(tmp_path, decision):
    candidate = {"id": "current", "label": "继续", "node": 1, "kind": "click"}
    visible = page([candidate])
    run = engine(
        tmp_path,
        [page(), visible, visible, page(after=True)],
        lambda **_: {"decision": decision, "model_call_count": 1},
    )
    assert run.run()["status"] == "completed"
    assert run.adapter.calls == 1
    assert run.state["block_review_history"][0]["decision"] == decision


def test_missing_credentials_cannot_turn_stall_into_confirmed_block(tmp_path):
    run = engine(
        tmp_path,
        [page(), page()],
        lambda **_: {"decision": "uncertain", "model_call_count": 0},
    )
    with pytest.raises(Blocked):
        run.run()
    assert run.state["block_review"]["state"] == "awaiting_jev"
    assert run.adapter.calls == 0


def test_timeout_after_dispatch_rechecks_result_without_replaying(tmp_path):
    candidate = {"id": "current", "label": "继续", "node": 1, "kind": "click"}
    visible = page([candidate])
    now = 0

    def sleep(seconds):
        nonlocal now
        now += max(seconds, 1)

    run = engine(
        tmp_path,
        [visible, page(after=True), page(after=True)],
        lambda **_: {"decision": "wait", "model_call_count": 1},
        timeout_ms=100,
    )
    execute = run.adapter.execute

    def dispatch(*args):
        nonlocal now
        result = execute(*args)
        now += 1
        return result

    run.adapter.execute = dispatch
    run.clock, run.sleep = lambda: now, sleep
    assert run.run()["status"] == "completed"
    assert run.adapter.calls == 1
    trace = json.loads((tmp_path / "evidence/jev-block-001.json").read_text())
    assert trace["before"]["dispatch"]["dispatched"] is True
    assert trace["after"]["after"] is True


def test_changed_identity_is_a_mechanical_stop_without_model(tmp_path):
    run = engine(
        tmp_path,
        [page(identity_ok=False)],
        lambda **_: pytest.fail("wrong object must not call Jev"),
    )
    with pytest.raises(Blocked, match="IDENTITY_CHANGED"):
        run.run()
    assert run.state["block_review"]["state"] == "mechanical"


def test_unqualified_model_block_is_not_accepted():
    class Model:
        @staticmethod
        def validate_choice(answer, _):
            return answer

    evidence = {"step": {"id": "choose", "allow_jev": False}}
    with patch("runner_core.target_judgment.prepare_model", return_value=(Model(), None)):
        result = review_block(
            reason="TIMEOUT",
            evidence=evidence,
            emit=lambda *a, **kw: None,
            transport=lambda _: {
                "answers": {
                    "block_review": {
                        "choice": "blocked",
                        "probabilities": {
                            "blocked": 0.6,
                            "ready": 0.2,
                            "wait": 0.1,
                            "uncertain": 0.1,
                        },
                        "confidence": 0.8,
                    }
                }
            },
        )
    assert result["decision"] == "uncertain"
    assert result["model_call_count"] == 1


def test_weak_wait_only_reads_until_control_appears(tmp_path):
    visible = page([{"id": "new", "label": "继续", "kind": "click", "node": 1}])
    run = engine(
        tmp_path, [page(), page(), page(), visible, visible, page(after=True)],
        lambda **_: {"decision": "uncertain", "raw_choice": "wait", "model_call_count": 1},
    )
    pauses = []
    run.clock = lambda: sum(pauses)
    run.sleep = pauses.append
    assert run.run()["status"] == "completed"
    assert pauses == [0.5, 0.5]
    assert run.adapter.calls == 1


def test_unchanged_weak_wait_expires_without_input(tmp_path):
    from itertools import repeat

    run = engine(
        tmp_path, repeat(page()),
        lambda **_: {"decision": "uncertain", "raw_choice": "wait", "model_call_count": 1},
    )
    pauses = []
    run.clock = lambda: sum(pauses)
    run.sleep = pauses.append
    with pytest.raises(Blocked, match="NO_ACTIONABLE_TARGET"):
        run.run()
    assert sum(pauses) == 8
    assert run.adapter.calls == 0


def test_identity_change_during_review_keeps_actual_stop_reason(tmp_path):
    run = engine(tmp_path, [page(), page(identity_ok=False)], lambda **_: {"decision": "wait"})
    with pytest.raises(Blocked, match="IDENTITY_CHANGED"):
        run.run()
    assert run.state["block_review"]["state"] == "mechanical"
    assert run.adapter.calls == 0
