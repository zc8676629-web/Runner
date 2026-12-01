"""真实Node helper+canonical文件预约+本机broker隔离回归；模拟pump，不连接浏览器。"""

import hashlib
import shutil
import threading
import time
from pathlib import Path

import pytest

from runner_core.mcp_session import McpSessionBroker

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def upload_scene(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node runtime unavailable")
    source = tmp_path / "test.csv"
    source.write_bytes(b"talent_id,label\nfixture,runner\n")
    url = "https://fixture.test/82/preselect-pool"
    broker = McpSessionBroker(
        url,
        "original",
        poll_timeout=0.02,
        upload_bridge={
            "node_executable": str(Path(node).resolve()),
            "helper_path": str(ROOT / "mcp-native-upload-helper.mjs"),
            "output_root": str(tmp_path),
        },
    )
    server = broker.server()
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    broker.hello({"url": url, "target_id": "original", "upload_proxy": True})
    requests = []
    errors = []
    mode = {"unknown": False}

    def pump():
        try:
            while not broker.closed:
                item = broker.next_command("original")
                if item.get("stop"):
                    return
                command = item.get("command")
                if not command:
                    continue
                requests.append(command)
                args = command["args"]
                broker.upload_authorize(
                    {
                        "transaction_id": args["transaction_id"],
                        "targetId": args["targetId"],
                        "url": args["url"],
                    }
                )
                if command["op"] == "upload_eval":
                    result = {
                        "url": url,
                        "result": {
                            "ok": True,
                            "label": "file",
                            "multiple": False,
                            "accept": ".csv",
                        },
                    }
                elif mode["unknown"]:
                    result = {"error": "fixture_delivery_unknown"}
                else:
                    assert command["op"] == "upload_set_files"
                    assert args["selector"].startswith('[data-runner-upload-id="')
                    assert args["files"] == [str(source.resolve())]
                    result = {"url": url, "result": {"filesSet": True}}
                broker.reply({"id": command["id"], "target_id": "original", "result": result})
        except Exception as error:
            errors.append(error)

    thread = threading.Thread(target=pump, daemon=True)
    thread.start()
    args = {
        "match": url,
        "target": "file",
        "observationToken": "fresh",
        "uploadId": "one",
        "timeoutMs": 3000,
        "files": [
            {
                "path": str(source),
                "size": source.stat().st_size,
                "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            }
        ],
    }
    yield broker, args, requests, mode
    broker.stop()
    thread.join(timeout=1)
    server.shutdown()
    server.server_close()
    assert not errors


def test_helper_and_pump_negotiate_capability_and_public_uploader_reuses_receipt(upload_scene):
    broker, args, requests, _ = upload_scene
    assert "native_upload" in broker.status()["capabilities"]
    result = broker.dispatch("native_upload", args)
    assert result["dispatched"] is True
    assert [c["op"] for c in requests] == ["upload_eval", "upload_eval", "upload_set_files"]
    repeated = broker.dispatch("native_upload", args)
    assert repeated["reused"] is True
    assert len(requests) == 3
    assert broker.token not in str(result)
    transaction = requests[0]["args"]
    with pytest.raises(ValueError, match="EXPIRED"):
        broker.upload_authorize(transaction)
    with pytest.raises(ValueError, match="UNSUPPORTED"):
        broker.dispatch("upload_set_files", {})


def test_missing_negotiation_never_advertises_or_dispatches_upload(tmp_path):
    broker = McpSessionBroker("https://fixture.test", "original")
    broker.hello({"url": broker.url, "target_id": "original", "upload_proxy": True})
    assert "native_upload" not in broker.status()["capabilities"]
    with pytest.raises(ValueError, match="UNSUPPORTED"):
        broker.dispatch("native_upload", {})
    broker.stop()


def test_large_files_reject_before_starting_helper(upload_scene, monkeypatch):
    broker, args, requests, _ = upload_scene
    monkeypatch.setattr(
        "runner_core.mcp_session.subprocess.Popen", lambda *a, **kw: pytest.fail("must not spawn")
    )
    args["files"][0]["size"] = 50 * 1024 * 1024
    result = broker.dispatch("native_upload", args)
    assert result["dispatched"] is False
    assert result["reason"] == "MCP_UPLOAD_REQUIRES_LOCAL_WORKER"
    assert requests == []


def test_unknown_delivery_journal_prevents_replay(upload_scene):
    broker, args, requests, mode = upload_scene
    mode["unknown"] = True
    result = broker.dispatch("native_upload", args)
    assert result["dispatched"] is None
    second = broker.dispatch("native_upload", args)
    assert second["dispatched"] is None
    assert second["reused"] is True
    assert len([c for c in requests if c["op"] == "upload_set_files"]) == 1


def test_transaction_rejects_other_commands_and_late_upload_rpc(upload_scene):
    broker, _, _, _ = upload_scene
    with broker.lock:
        broker.active_upload = {
            "id": "current",
            "url": broker.url,
            "deadline": time.monotonic() + 10,
        }
    with pytest.raises(ValueError, match="PAGE_BUSY"):
        broker.dispatch("eval", {"match": broker.url, "expr": "read"})
    with pytest.raises(ValueError, match="EXPIRED"):
        broker.upload_rpc(
            {
                "transaction_id": "old",
                "op": "set_files",
                "args": {"targetId": "original", "url": broker.url},
            }
        )
    with broker.lock:
        broker.active_upload = None


def test_hung_helper_is_killed_and_transaction_cannot_accept_late_rpc(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node runtime unavailable")
    helper = tmp_path / "hung-helper.mjs"
    helper.write_text(
        'let data="";for await(const x of process.stdin)data+=x;'
        'if(JSON.parse(data).mode==="capabilities")console.log(JSON.stringify('
        "{protocol:1,upload_proxy:true,limit_exclusive_bytes:52428800}));"
        "else await new Promise(r=>setTimeout(r,10000));"
    )
    broker = McpSessionBroker(
        "https://fixture.test",
        "original",
        upload_bridge={
            "node_executable": str(Path(node).resolve()),
            "helper_path": str(helper),
            "output_root": str(tmp_path),
        },
    )
    broker.upload_endpoint = "http://127.0.0.1:1"
    broker.hello({"url": broker.url, "target_id": "original", "upload_proxy": True})
    try:
        result = broker.dispatch(
            "native_upload",
            {
                "match": broker.url,
                "timeoutMs": 100,
                "uploadId": "once",
                "target": "file",
                "observationToken": "fresh",
                "files": [{"path": str(tmp_path / "unused"), "size": 0, "sha256": "0" * 64}],
            },
        )
        assert result["dispatched"] is None
        assert result["reason"] == "MCP_UPLOAD_HELPER_UNKNOWN"
        assert broker.upload_process is None
        assert broker.active_upload is None
        with pytest.raises(ValueError, match="EXPIRED"):
            broker.upload_authorize(
                {"transaction_id": "late", "targetId": "original", "url": broker.url}
            )
    finally:
        broker.stop()


@pytest.mark.parametrize("output", ["{}", "{}\\nextra log", '{"dispatched":0}'])
def test_malformed_helper_receipt_is_never_accepted_as_unknown_success(tmp_path, output):
    import json

    node = shutil.which("node")
    if not node:
        pytest.skip("Node runtime unavailable")
    helper = tmp_path / "malformed.mjs"
    helper.write_text(
        'let data="";for await(const x of process.stdin)data+=x;'
        'if(JSON.parse(data).mode==="capabilities")console.log(JSON.stringify('
        "{protocol:1,upload_proxy:true,limit_exclusive_bytes:52428800}));"
        "else process.stdout.write(" + json.dumps(output) + ");"
    )
    broker = McpSessionBroker(
        "https://fixture.test",
        "original",
        upload_bridge={
            "node_executable": str(Path(node).resolve()),
            "helper_path": str(helper),
            "output_root": str(tmp_path),
        },
    )
    broker.upload_endpoint = "http://127.0.0.1:1"
    broker.hello({"url": broker.url, "target_id": "original", "upload_proxy": True})
    try:
        result = broker.dispatch(
            "native_upload",
            {
                "match": broker.url,
                "timeoutMs": 100,
                "uploadId": "once",
                "target": "file",
                "observationToken": "fresh",
                "files": [{"path": str(tmp_path / "unused"), "size": 0, "sha256": "0" * 64}],
            },
        )
        assert result["dispatched"] is None
        assert result["reason"] == "MCP_UPLOAD_HELPER_UNKNOWN"
    finally:
        broker.stop()


def test_node_helper_stdout_is_single_receipt_and_stdin_has_one_mib_limit():
    import json
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("Node runtime unavailable")
    helper = str(ROOT / "mcp-native-upload-helper.mjs")
    capability = subprocess.run(
        [node, helper],
        input='{"mode":"capabilities"}',
        capture_output=True,
        text=True,
        timeout=3,
        check=True,
    )
    assert len(capability.stdout.splitlines()) == 1
    assert json.loads(capability.stdout)["upload_proxy"] is True
    oversized = subprocess.run(
        [node, helper],
        input="private-token-" + "x" * (1024 * 1024),
        capture_output=True,
        text=True,
        timeout=3,
    )
    assert oversized.returncode != 0
    assert len(oversized.stdout.splitlines()) == 1
    assert json.loads(oversized.stdout)["reason"] == "MCP_UPLOAD_HELPER_FAILURE"
    assert "private-token" not in oversized.stdout + oversized.stderr
    assert oversized.stderr == ""
