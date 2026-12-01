"""受控页面族交接broker回归，不访问浏览器。"""

from concurrent.futures import ThreadPoolExecutor

import pytest

from runner_core.mcp_session import McpSessionBroker


@pytest.fixture
def broker():
    value = McpSessionBroker("https://demo.test/82/execution", "root", command_timeout=0.2)
    value.hello({"url": value.url, "target_id": "root", "page_handoff": True})
    yield value
    value.stop()


def contract():
    return {
        "version": 1,
        "mode": "new_child",
        "timeout_ms": 200,
        "expected_url": "https://demo.test/82/manuscript-review/19?platform=xhs&tab=outline",
    }


def event(broker, command):
    child = {
        "target_id": "child",
        "parent_target_id": "root",
        "opener_target_id": "root",
        "opener_frame_id": None,
        "lineage": "cdp_opener_id",
        "creation_fence_id": "fence",
        "creation_verified": True,
        "expected_url": contract()["expected_url"],
        "command_id": command["id"],
        "intent_id": command["args"].get("handoff_intent_id"),
        "url": contract()["expected_url"],
    }
    return {
        "dispatched": True,
        "url": contract()["expected_url"],
        "page_handoff": {
            "status": "bound",
            "handoff_id": "fence",
            "command_id": command["id"],
            "intent_id": command["args"].get("handoff_intent_id"),
            "source_target_id": "root",
            "root_target_id": "root",
            "target_id": "child",
            "active_target_id": "child",
            "url": contract()["expected_url"],
            "family": [*broker.owned_family.values(), child],
        },
    }


def test_handoff_changes_active_pin_while_all_pump_auth_remains_root(broker):
    with ThreadPoolExecutor() as pool:
        future = pool.submit(
            broker.dispatch, "native_act", {"match": broker.url, "page_handoff": contract()}
        )
        command = broker.next_command("root")["command"]
        receipt = event(broker, command)
        assert broker.reply({"id": command["id"], "target_id": "root", "result": receipt})[
            "accepted"
        ]
        assert future.result()["page_handoff"]["status"] == "bound"
    status = broker.status()
    assert status["execution_pin"]["target_id"] == "child"
    assert status["execution_anchor"]["target_id"] == "root"
    assert len(status["owned_page_family"]) == 2
    assert "page_handoff" in status["capabilities"]
    with pytest.raises(ValueError, match="PIN_MISMATCH"):
        broker.next_command("child")
    with ThreadPoolExecutor() as pool:
        future = pool.submit(
            broker.dispatch,
            "page_handoff",
            {
                "match": broker.current_url,
                "mode": "return_parent",
                "source_target_id": "child",
                "expected_target_id": "root",
            },
        )
        command = broker.next_command("root")["command"]
        returned = {
            "url": broker.url,
            "page_handoff": {
                "status": "returned_parent",
                "handoff_id": "return-fence",
                "command_id": command["id"],
                "source_target_id": "child",
                "root_target_id": "root",
                "target_id": "root",
                "active_target_id": "root",
                "url": broker.url,
                "family": list(broker.owned_family.values()),
            },
        }
        assert broker.reply({"id": command["id"], "target_id": "root", "result": returned})[
            "accepted"
        ]
        assert future.result()["page_handoff"]["status"] == "returned_parent"
    assert broker.current_target_id == "root"


@pytest.mark.parametrize(
    "mutation", ["command", "fence", "opener", "lineage", "existing", "record", "root"]
)
def test_unproven_or_mismatched_receipt_never_rebinds(broker, mutation):
    with ThreadPoolExecutor() as pool:
        future = pool.submit(
            broker.dispatch, "native_act", {"match": broker.url, "page_handoff": contract()}
        )
        command = broker.next_command("root")["command"]
        receipt = event(broker, command)
        item = receipt["page_handoff"]
        if mutation == "command":
            item["command_id"] = "other"
        if mutation == "fence":
            item["family"][1]["creation_fence_id"] = "other"
        if mutation == "opener":
            item["family"][1]["opener_target_id"] = "foreign"
        if mutation == "lineage":
            item["family"][1]["lineage"] = "guessed_same_origin"
        if mutation == "existing":
            item["family"][0] = {"target_id": "root", "parent_target_id": "child"}
        if mutation == "record":
            receipt["url"] = item["url"] = receipt["url"].replace("/19?", "/20?")
        if mutation == "root":
            item["root_target_id"] = "other"
        with pytest.raises(ValueError, match="PAGE_HANDOFF"):
            broker.reply({"id": command["id"], "target_id": "root", "result": receipt})
        assert future.result()["dispatched"] is None
    assert broker.current_target_id == "root"
    assert len(broker.owned_family) == 1


def test_no_capability_or_undeclared_parent_cannot_queue_handoff():
    value = McpSessionBroker("https://demo.test/82/execution", "root")
    value.hello({"url": value.url, "target_id": "root"})
    try:
        with pytest.raises(ValueError, match="CAPABILITY"):
            value.dispatch("native_act", {"match": value.url, "page_handoff": contract()})
        with pytest.raises(ValueError, match="PARENT_BINDING"):
            value.dispatch("page_handoff", {"match": value.url, "mode": "return_parent"})
        assert value.pending.empty()
    finally:
        value.stop()


def test_late_handoff_updates_only_owned_page_fact_with_same_persisted_intent(broker):
    with ThreadPoolExecutor() as pool:
        future = pool.submit(
            broker.dispatch,
            "native_act",
            {
                "match": broker.url,
                "page_handoff": contract(),
                "handoff_intent_id": "armed-intent-1",
            },
        )
        command = broker.next_command("root")["command"]
        original = future.result()
        assert original["dispatched"] is None
    receipt = event(broker, command)
    response = broker.reply({"id": command["id"], "target_id": "root", "result": receipt})
    assert response["accepted"] is False
    assert response["reconciled"] is True
    assert broker.status()["execution_pin"]["target_id"] == "child"
    assert broker.status()["last_handoff"]["intent_id"] == "armed-intent-1"
    assert original["dispatched"] is None
    assert broker.completed_count == 0
    assert (
        broker.reply({"id": command["id"], "target_id": "root", "result": receipt})["accepted"]
        is False
    )


def test_late_handoff_with_foreign_intent_never_changes_active_target(broker):
    with ThreadPoolExecutor() as pool:
        future = pool.submit(
            broker.dispatch,
            "native_act",
            {
                "match": broker.url,
                "page_handoff": contract(),
                "handoff_intent_id": "armed-intent-1",
            },
        )
        command = broker.next_command("root")["command"]
        assert future.result()["dispatched"] is None
    receipt = event(broker, command)
    receipt["page_handoff"]["intent_id"] = "unrelated-intent"
    with pytest.raises(ValueError, match="RECEIPT_MISMATCH"):
        broker.reply({"id": command["id"], "target_id": "root", "result": receipt})
    assert broker.current_target_id == "root"


def test_same_intent_cannot_replay_after_unknown_dispatch(broker):
    args = {"match": broker.url, "page_handoff": contract(), "handoff_intent_id": "single-intent"}
    with ThreadPoolExecutor() as pool:
        future = pool.submit(broker.dispatch, "native_act", args)
        broker.next_command("root")
        assert future.result()["dispatched"] is None
    with pytest.raises(ValueError, match="INTENT_ALREADY_USED"):
        broker.dispatch("native_act", args)
    assert broker.pending.empty()
