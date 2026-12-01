"""仅有worker派发前拒绝证据时才纠正本地填写步骤的未知状态。"""

import hashlib
import json

import pytest

from runner_core.engine import Blocked, atomic_json
from runner_core.task_queue import TaskQueue


def fixture(tmp_path, *, reason="task_scope_required", op="fill_batch"):
    queue = TaskQueue(tmp_path / "queue")
    with queue.locked() as state:
        state["tasks"]["one"] = {"id": "one", "status": "blocked"}
    out = queue.root / "runs" / "one"
    out.mkdir(parents=True)
    atomic_json(
        out / "plan.json", {"steps": [{"id": "local-fields", "op": op, "after": "form_verified"}]}
    )
    atomic_json(
        out / "state.json",
        {
            "index": 0,
            "actions": {
                "local-fields": {
                    "status": "uncertain",
                    "elapsed": 45,
                    "armed_at_ms": 1,
                    "receipt": {"dispatched": None, "reason": reason},
                }
            },
        },
    )
    events = [
        {"event": "action_armed", "step": "local-fields"},
        {
            "event": "calendar_transport_error",
            "operation": "eval",
            "http_status": 500,
            "detail": json.dumps({"error": "Error", "reason": reason}),
        },
    ]
    raw = "\n".join(json.dumps(x) for x in events).encode()
    (out / "events.jsonl").write_bytes(raw)
    return queue, out, hashlib.sha256(raw).hexdigest()


def test_proven_scope_guard_rejection_preserves_history_and_rearms_only_local_step(tmp_path):
    queue, out, checksum = fixture(tmp_path)
    queue.reconcile_rejected_rpc(
        "one",
        step_id="local-fields",
        event_sha256=checksum,
        cause="confirmed worker rejected first RPC before dispatch",
    )
    state = json.loads((out / "state.json").read_text())
    assert state["actions"]["local-fields"]["receipt"]["dispatched"] is False
    assert state["actions"]["local-fields"]["delivery"] == "not_started"
    assert state["delivery_resolutions"][0]["previous"]["receipt"]["dispatched"] is None
    assert json.loads(queue.path.read_text())["tasks"]["one"]["status"] == "blocked"


def test_unknown_delivery_or_nonlocal_step_is_never_rearmed(tmp_path):
    for label, reason, op in [
        ("unknown", "lost_connection", "fill_batch"),
        ("submit", "task_scope_required", "click"),
    ]:
        queue, out, checksum = fixture(tmp_path / label, reason=reason, op=op)
        before = (out / "state.json").read_bytes()
        with pytest.raises(Blocked):
            queue.reconcile_rejected_rpc(
                "one", step_id="local-fields", event_sha256=checksum, cause="fixture"
            )
        assert (out / "state.json").read_bytes() == before


def test_changed_event_proof_does_not_override_unknown_receipt(tmp_path):
    queue, out, checksum = fixture(tmp_path)
    (out / "events.jsonl").write_text("changed")
    with pytest.raises(Blocked, match="EVENT_CHANGED"):
        queue.reconcile_rejected_rpc(
            "one", step_id="local-fields", event_sha256=checksum, cause="fixture"
        )
