"""复用已连接 MCP 的本机取件站。

ExistingSession 继续发送原 HTTP 协议；一个存活的 MCP pump 领取并回传。
本模块不导入浏览器、不连接 CDP、不调用模型；命令领取一次，超时后绝不重新入队。
"""

import base64
import hmac
import json
import os
import queue
import secrets
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .page_handoff import child_provenance_verified, validate_page_handoff
from .uploads import validate_upload


@dataclass
class Command:
    """一次指令的派发状态；领取与超时使用同一把锁决定，避免迟到后重放。"""

    op: str
    args: dict
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    done: threading.Event = field(default_factory=threading.Event)
    claimed: bool = False
    cancelled: bool = False
    result: dict | None = None
    transaction_id: str | None = None


class McpSessionBroker:
    """单 MCP 执行方、单原始 target 的鉴权队列，兼容 ExistingSession 的必需接口。"""

    def __init__(
        self,
        url,
        target_id,
        *,
        command_timeout=12,
        poll_timeout=1,
        evidence_root=None,
        allow_same_origin_navigation=False,
        project_id=None,
        upload_bridge=None,
    ):
        """固定本轮标签和超时；token 仅写本机私有配置，不进入共享代码。"""
        self.url, self.target_id = url, target_id
        self.current_url = url
        self.current_target_id = target_id
        self.owned_family = {
            target_id: {"target_id": target_id, "parent_target_id": None, "url": url}
        }
        self.handoff_commands = {}
        self.handoff_intents = {}
        self.last_handoff = None
        self.pump_page_handoff = False
        self.pump_background_page_handoff = False
        self.pump_owned_page_cleanup = False
        self.project_id = project_id
        self.pump_native_display_activation = False
        self.allow_same_origin_navigation = allow_same_origin_navigation
        self.evidence_root = Path(evidence_root).resolve() if evidence_root else None
        self.evidence_files = set()
        self.observed_urls = {url}
        self.token = secrets.token_urlsafe(32)
        self.command_timeout, self.poll_timeout = command_timeout, poll_timeout
        self.pending = queue.Queue(maxsize=16)
        self.commands = {}
        self.lock = threading.Lock()
        self.attached = False
        self.closed = False
        self.title = ""
        self.last_seen = 0
        self.completed_count = 0
        self.bootstrap_nonce = None
        self.bootstrap_config = None
        self.upload_bridge = upload_bridge
        self.upload_helper_ready = self.probe_upload_helper(upload_bridge)
        self.pump_upload_proxy = False
        self.pump_native_range_keys = False
        self.pump_navigation_recovery = False
        self.pump_native_document_reload = False
        self.active_upload = None
        self.upload_endpoint = None
        self.upload_process = None

    def configure_bootstrap(self, config):
        """发放仅领取一次的本机启动凭据；MCP代码回显不包含存活会话token。"""
        with self.lock:
            self.bootstrap_config = dict(config)
            self.bootstrap_nonce = secrets.token_urlsafe(32)
            return {"endpoint": config["endpoint"], "nonce": self.bootstrap_nonce}

    def take_bootstrap(self, value):
        """领取后立即销毁nonce，重复领取或错误nonce不返回配置。"""
        with self.lock:
            supplied = value.get("nonce")
            if (
                self.closed
                or self.bootstrap_config is None
                or not isinstance(supplied, str)
                or not hmac.compare_digest(supplied, self.bootstrap_nonce)
            ):
                raise ValueError("MCP_REUSE_BOOTSTRAP_DENIED")
            config = self.bootstrap_config
            self.bootstrap_config = None
            self.bootstrap_nonce = None
            return config

    def hello(self, value):
        """首次 pump 必须确认原始 target 与完整 URL；已领取过的会话不接受第二个 pump。"""
        with self.lock:
            if self.attached or self.closed:
                return {"accepted": False}
            if value.get("target_id") != self.target_id or value.get("url") != self.url:
                raise ValueError("MCP_REUSE_PIN_MISMATCH")
            self.attached = True
            self.pump_upload_proxy = value.get("upload_proxy") is True
            self.pump_native_range_keys = value.get("native_range_keys") is True
            self.pump_navigation_recovery = value.get("navigation_recovery") is True
            self.pump_native_document_reload = value.get("native_document_reload") is True
            self.pump_page_handoff = value.get("page_handoff") is True
            self.pump_background_page_handoff = (
                self.pump_page_handoff and value.get("background_page_handoff") is True
            )
            self.pump_owned_page_cleanup = (
                self.pump_page_handoff and value.get("owned_page_cleanup") is True
            )
            self.pump_native_display_activation = value.get("native_display_activation") is True
            self.title = str(value.get("title", ""))[:500]
            self.last_seen = time.monotonic()
        return {"accepted": True}

    def status(self):
        """只读返回原 Page 的绑定记录；无 pump/心跳失联时不伪报浏览器已连接。"""
        connected = self.attached and not self.closed and time.monotonic() - self.last_seen < 15
        return {
            "status": "connected" if connected else "disconnected",
            "transport": "existing_mcp_page",
            "capabilities": ["native_act", "pinned_page", "mcp_reused_connection"]
            + (["page_handoff"] if self.pump_page_handoff else [])
            + (["background_page_handoff"] if self.pump_background_page_handoff else [])
            + (["owned_page_cleanup"] if self.pump_owned_page_cleanup else [])
            + (["native_display_activation"] if self.pump_native_display_activation else [])
            + (["screenshot_async"] if self.evidence_root else [])
            + (["native_upload"] if self.upload_helper_ready and self.pump_upload_proxy else [])
            + (["native_range_keys"] if self.pump_native_range_keys else [])
            + (["navigation_recovery"] if self.pump_navigation_recovery else [])
            + (["native_document_reload"] if self.pump_native_document_reload else []),
            "execution_pin": {
                "page_id": self.current_target_id,
                "target_id": self.current_target_id,
                "closed": self.closed,
            },
            "execution_anchor": {
                "target_id": self.target_id,
                "url": self.owned_family[self.target_id]["url"],
            },
            "owned_page_family": list(self.owned_family.values()),
            "last_handoff": self.last_handoff,
            "pages": [
                {
                    "page_id": self.current_target_id,
                    "target_id": self.current_target_id,
                    "url": self.current_url,
                    "title": self.title,
                }
            ]
            if connected
            else [],
            "commands_completed": self.completed_count,
            "download_policy_changed": False,
        }

    def dispatch(self, op, args):
        """提交一次请求；未领取即超时返回 false，已领取且回执缺失返回 unknown。"""
        if not isinstance(args, dict):
            raise ValueError("MCP_REUSE_ARGUMENTS_REQUIRED")
        if op == "status":
            return self.status()
        with self.lock:
            if self.active_upload:
                raise ValueError("MCP_UPLOAD_PAGE_BUSY")
        if op == "native_upload":
            if not self.upload_helper_ready or not self.pump_upload_proxy:
                raise ValueError("MCP_REUSE_UNSUPPORTED_OPERATION")
            return self.native_upload(args)
        if op == "screenshot_async":
            if not self.evidence_root:
                return {"accepted": False, "status": "missing_transport_capability"}
            return self.enqueue_screenshot(args)
        if op in {"native_act", "page_handoff"}:
            intent = args.get("handoff_intent_id")
            if intent is not None and (not isinstance(intent, str) or not 1 <= len(intent) <= 128):
                raise ValueError("PAGE_HANDOFF_INTENT_INVALID")
        if op == "page_handoff":
            if (
                not self.pump_page_handoff
                or not isinstance(args.get("expected_target_id"), str)
                or not args["expected_target_id"]
                or args.get("mode") != "return_parent"
                or args.get("source_target_id") != self.current_target_id
                or args.get("expected_target_id")
                != self.owned_family[self.current_target_id]["parent_target_id"]
            ):
                raise ValueError("PAGE_HANDOFF_PARENT_BINDING_REQUIRED")
        if op == "native_act" and args.get("page_handoff") is not None:
            if not self.pump_page_handoff:
                raise ValueError("PAGE_HANDOFF_CAPABILITY_REQUIRED")
            self.validate_child_contract(args["page_handoff"])
        if op == "native_act" and args.get("operation") == "recover_navigation":
            recovery = args.get("navigationRecovery")
            if (
                not self.pump_navigation_recovery
                or not isinstance(recovery, dict)
                or recovery.get("target_id") != self.current_target_id
                or recovery.get("expected_url") != self.current_url
                or recovery.get("no_unknown_business_submission") is not True
            ):
                raise ValueError("NAVIGATION_RECOVERY_PIN_AND_ACK_REQUIRED")
        if op == "native_act" and args.get("documentReload") is not None:
            recovery = args["documentReload"]
            if (
                not self.pump_native_document_reload
                or not isinstance(recovery, dict)
                or recovery.get("target_id") != self.current_target_id
                or recovery.get("expected_url") != self.current_url
                or recovery.get("no_unknown_business_submission") is not True
            ):
                raise ValueError("DOCUMENT_RELOAD_PIN_AND_ACK_REQUIRED")
        if op == "native_act" and args.get("windowDisplay") is not None:
            display = args["windowDisplay"]
            if (
                not self.pump_native_display_activation
                or self.current_target_id != self.target_id
                or not isinstance(display, dict)
                or display != {"kind": "fullscreen", "activatePinnedTarget": self.target_id}
                or args.get("page_handoff")
            ):
                raise ValueError("WINDOW_DISPLAY_ORIGINAL_PIN_REQUIRED")
        if op == "close_owned_children":
            targets = args.get("targets")
            if (
                not self.pump_owned_page_cleanup
                or self.current_target_id != self.target_id
                or not isinstance(targets, list)
                or not targets
                or any(not self.cleanup_target_verified(proof) for proof in targets)
            ):
                raise ValueError("OWNED_PAGE_CLEANUP_IDENTITY_MISMATCH")
            if self.status()["status"] != "connected":
                raise ValueError("MCP_REUSE_PUMP_NOT_CONNECTED")
            return self.queue_command(op, args)
        if op not in {"eval", "native_act", "page_handoff"}:
            raise ValueError("MCP_REUSE_UNSUPPORTED_OPERATION")
        if not self.accepts_match(args.get("match")):
            raise ValueError("MCP_REUSE_URL_MISMATCH")
        if self.status()["status"] != "connected":
            raise ValueError("MCP_REUSE_PUMP_NOT_CONNECTED")
        return self.queue_command(op, args)

    def queue_command(self, op, args, *, transaction_id=None, timeout=None):
        """共用一次领取/回执队列，内部上传命令保留所属事务以便超时撤销。"""
        command = Command(op, args, transaction_id=transaction_id)
        with self.lock:
            if self.closed:
                raise ValueError("MCP_REUSE_PUMP_NOT_CONNECTED")
            if self.active_upload and transaction_id != self.active_upload["id"]:
                raise ValueError("MCP_UPLOAD_PAGE_BUSY")
            if transaction_id is not None and not self.active_upload:
                raise ValueError("MCP_UPLOAD_TRANSACTION_EXPIRED")
            intent = args.get("handoff_intent_id")
            is_handoff = (op == "native_act" and args.get("page_handoff")) or op == "page_handoff"
            if is_handoff and intent:
                if intent in self.handoff_intents:
                    raise ValueError("PAGE_HANDOFF_INTENT_ALREADY_USED")
                self.handoff_intents[intent] = command.id
            self.commands[command.id] = command
            if (
                op == "native_act" and args.get("page_handoff") or op == "page_handoff"
            ) and args.get("handoff_intent_id"):
                self.handoff_commands[command.id] = command
        try:
            self.pending.put_nowait(command)
        except queue.Full:
            with self.lock:
                self.commands.pop(command.id, None)
                self.handoff_commands.pop(command.id, None)
                intent = args.get("handoff_intent_id")
                if self.handoff_intents.get(intent) == command.id:
                    self.handoff_intents.pop(intent)
            raise ValueError("MCP_REUSE_QUEUE_FULL") from None
        if command.done.wait(self.command_timeout if timeout is None else timeout):
            return command.result
        with self.lock:
            # reply 与超时同时发生时，优先返回已经持久在本次请求中的原回执。
            if command.done.is_set():
                return command.result
            command.cancelled = True
            self.commands.pop(command.id, None)
            claimed = command.claimed
            if not claimed:
                self.handoff_commands.pop(command.id, None)
                intent = args.get("handoff_intent_id")
                if self.handoff_intents.get(intent) == command.id:
                    self.handoff_intents.pop(intent)
        if op in {"native_act", "upload_set_files", "page_handoff"}:
            return {
                "dispatched": None if claimed else False,
                "reason": "mcp_reply_unknown" if claimed else "mcp_not_dispatched",
            }
        raise TimeoutError("MCP_REUSE_OBSERVATION_TIMEOUT")

    @staticmethod
    def probe_upload_helper(config):
        """离线探测包内helper协议；失败不宣告上传能力，不连接浏览器。"""
        if not isinstance(config, dict):
            return False
        try:
            node, helper = Path(config["node_executable"]), Path(config["helper_path"])
            if not node.is_absolute() or not helper.is_absolute() or not os.access(node, os.X_OK):
                return False
            if not Path(config["output_root"]).is_absolute():
                return False
            result = subprocess.run(
                [str(node), str(helper)],
                input='{"mode":"capabilities"}',
                text=True,
                capture_output=True,
                timeout=3,
                check=True,
            )
            value = json.loads(result.stdout)
            return (
                isinstance(value, dict)
                and value.get("protocol") == 1
                and value.get("upload_proxy") is True
                and value.get("limit_exclusive_bytes") == 50 * 1024 * 1024
            )
        except (KeyError, OSError, ValueError, subprocess.SubprocessError):
            return False

    def upload_authorize(self, value):
        """只认可仍存活的单次上传事务，拒绝迟到RPC和不同对象。"""
        with self.lock:
            active = self.active_upload
            accepted = bool(
                active
                and not self.closed
                and time.monotonic() < active["deadline"]
                and value.get("transaction_id") == active["id"]
                and value.get("targetId") == self.current_target_id
                and value.get("url") == active["url"] == self.current_url
            )
        if not accepted:
            raise ValueError("MCP_UPLOAD_TRANSACTION_EXPIRED_OR_MISMATCHED")
        return {"accepted": True}

    def upload_rpc(self, value):
        """活动helper独占使用内部eval/set_files，不接受普通请求伪造内部操作。"""
        args = value.get("args", {})
        if not isinstance(args, dict) or value.get("op") not in {"eval", "set_files"}:
            raise ValueError("MCP_UPLOAD_PROXY_OPERATION_INVALID")
        transaction = value.get("transaction_id")
        binding = {
            "transaction_id": transaction,
            "targetId": args.get("targetId"),
            "url": args.get("url"),
        }
        self.upload_authorize(binding)
        with self.lock:
            timeout = max(0.01, self.active_upload["deadline"] - time.monotonic())
        result = self.queue_command(
            "upload_" + value["op"],
            {**args, "transaction_id": transaction, "match": args["url"]},
            transaction_id=transaction,
            timeout=timeout,
        )
        self.upload_authorize(binding)
        if result.get("error"):
            raise ValueError("MCP_UPLOAD_PROXY_BROWSER_ERROR")
        return {
            "targetId": self.current_target_id,
            "url": args["url"],
            "result": result.get("result"),
        }

    def native_upload(self, args):
        """单次helper复用canonical uploader；stdin传私有配置，超时撤销事务且不重放。"""
        if not self.upload_helper_ready or not self.pump_upload_proxy or not self.upload_endpoint:
            return {
                "dispatched": False,
                "terminal": True,
                "reason": "UPLOAD_WORKER_UPGRADE_REQUIRED",
            }
        upload = validate_upload(
            {"upload": {"files": args.get("files"), "timeout_ms": args.get("timeoutMs", 30000)}}
        )
        if sum(file["size"] for file in upload["files"]) >= 50 * 1024 * 1024:
            return {
                "dispatched": False,
                "terminal": True,
                "reason": "MCP_UPLOAD_REQUIRES_LOCAL_WORKER",
            }
        if not self.accepts_match(args.get("match")) or self.status()["status"] != "connected":
            raise ValueError("MCP_REUSE_URL_MISMATCH")
        timeout = upload["timeout_ms"] / 1000
        transaction = uuid.uuid4().hex
        with self.lock:
            if self.active_upload or self.commands:
                raise ValueError("MCP_UPLOAD_PAGE_BUSY")
            self.active_upload = {
                "id": transaction,
                "url": self.current_url,
                "deadline": time.monotonic() + timeout + 2,
            }
        process = None
        try:
            config = self.upload_bridge
            payload = {
                "endpoint": self.upload_endpoint,
                "token": self.token,
                "transaction_id": transaction,
                "targetId": self.current_target_id,
                "url": self.current_url,
                "outputRoot": config["output_root"],
                "timeoutMs": upload["timeout_ms"],
                "upload": args,
            }
            process = subprocess.Popen(
                [config["node_executable"], config["helper_path"]],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            with self.lock:
                self.upload_process = process
                if self.closed:
                    process.kill()
            stdout, _ = process.communicate(json.dumps(payload), timeout=timeout + 2)
            result = json.loads(stdout)
            if (
                not isinstance(result, dict)
                or "dispatched" not in result
                or not any(result["dispatched"] is state for state in (True, False, None))
            ):
                raise ValueError("MCP_UPLOAD_HELPER_RECEIPT_INVALID")
            return result
        except (OSError, ValueError, subprocess.SubprocessError):
            if process is not None and process.poll() is None:
                process.kill()
                process.communicate()
            return {
                "dispatched": None,
                "status": "delivery_unknown",
                "reason": "MCP_UPLOAD_HELPER_UNKNOWN",
            }
        finally:
            with self.lock:
                for command_id, command in list(self.commands.items()):
                    if command.transaction_id == transaction:
                        command.cancelled = True
                        command.result = {"error": "MCP_UPLOAD_TRANSACTION_EXPIRED"}
                        command.done.set()
                        self.commands.pop(command_id, None)
                self.active_upload = None
                self.upload_process = None

    def accepts_url(self, url):
        """只允许原页，或显式开启的同源导航；不将新标签纳入绑定。"""
        if url == self.url or (self.pump_page_handoff and url == self.current_url):
            return True
        if not self.allow_same_origin_navigation or not isinstance(url, str):
            return False
        original, candidate = urlsplit(self.url), urlsplit(url)
        return (
            not candidate.username
            and not candidate.password
            and (candidate.scheme, candidate.netloc) == (original.scheme, original.netloc)
        )

    def accepts_match(self, value):
        """允许已观察地址及同源环境根；业务对象仍由产品guard严格核验。"""
        if value == self.url or (self.pump_page_handoff and value == self.current_url):
            return True
        if not self.allow_same_origin_navigation:
            return False
        root = urlsplit(self.url)
        return value in self.observed_urls or value in {
            f"{root.scheme}://{root.netloc}",
            f"{root.scheme}://{root.netloc}/",
        }

    def validate_child_contract(self, contract):
        """公共交接只接受完整声明目标；产品项目/记录绑定由计划契约再核验。"""
        cross = isinstance(contract, dict) and "source_url" in contract
        fields = {"version", "mode", "expected_url", "timeout_ms"}
        if (
            not isinstance(contract, dict)
            or set(contract) != (fields | {"source_url", "project_id"} if cross else fields)
            or type(contract.get("version")) is not int
            or contract["version"] != 1
            or contract.get("mode") != "new_child"
            or type(contract.get("timeout_ms")) is not int
            or not 1 <= contract["timeout_ms"] <= 10000
            or not isinstance(contract.get("expected_url"), str)
        ):
            raise ValueError("PAGE_HANDOFF_INVALID_CONTRACT")
        if cross:
            if (
                not self.pump_background_page_handoff
                or self.current_target_id != self.target_id
                or contract["source_url"] != self.current_url
            ):
                raise ValueError("PAGE_HANDOFF_EXPECTED_URL_NOT_BOUND")
            validate_page_handoff({"op": "click", "page_handoff": contract}, self.url, self.project_id)
            return
        expected, root = urlsplit(contract["expected_url"]), urlsplit(self.url)
        query = parse_qs(expected.query, keep_blank_values=True)
        if (
            expected.username
            or expected.password
            or expected.fragment
            or (expected.scheme, expected.netloc) != (root.scheme, root.netloc)
            or expected.path in {"", "/"}
            or any(len(values) != 1 for values in query.values())
        ):
            raise ValueError("PAGE_HANDOFF_EXPECTED_URL_NOT_BOUND")

    def apply_handoff(self, command, result):
        """仅当前已领取动作的声明交接可扩展owned family，不按URL搜现存页面。"""
        event = result.get("page_handoff")
        if not isinstance(event, dict) or event.get("status") not in {"bound", "returned_parent"}:
            return False
        target = event.get("active_target_id")
        if (
            self.closed
            or not self.pump_page_handoff
            or event.get("root_target_id") != self.target_id
            or event.get("source_target_id") != self.current_target_id
            or event.get("command_id") != command.id
            or event.get("intent_id") != command.args.get("handoff_intent_id")
            or not isinstance(event.get("handoff_id"), str)
            or not event["handoff_id"]
            or target != event.get("target_id")
            or not isinstance(event.get("family"), list)
            or event.get("url") != result.get("url")
        ):
            raise ValueError("PAGE_HANDOFF_RECEIPT_MISMATCH")
        family = event["family"]
        if any(
            not isinstance(item, dict) or not isinstance(item.get("target_id"), str)
            for item in family
        ):
            raise ValueError("PAGE_HANDOFF_FAMILY_INVALID")
        claimed = {item["target_id"]: item for item in family}
        if len(claimed) != len(family) or target not in claimed:
            raise ValueError("PAGE_HANDOFF_FAMILY_INVALID")
        for existing, item in self.owned_family.items():
            if existing not in claimed or (
                {k: v for k, v in claimed[existing].items() if k != "url"}
                != {k: v for k, v in item.items() if k != "url"}
            ):
                raise ValueError("PAGE_HANDOFF_FAMILY_CHANGED")
        if event["status"] == "bound":
            contract = command.args.get("page_handoff")
            if (
                command.op != "native_act"
                or not contract
                or target in self.owned_family
                or "dispatched" not in result
                or not (result["dispatched"] is True or result["dispatched"] is None)
            ):
                raise ValueError("PAGE_HANDOFF_UNDECLARED_TRANSITION")
            self.validate_child_contract(contract)
            child = claimed[target]
            if (
                set(claimed) != set(self.owned_family) | {target}
                or child.get("parent_target_id") != self.current_target_id
                or child.get("opener_target_id") != self.current_target_id
                or not child_provenance_verified(child)
                or ("source_url" in contract and (
                    child.get("lineage") != "guarded_background_create"
                    or child.get("cross_origin") is not True
                ))
                or child.get("creation_fence_id") != event["handoff_id"]
                or child.get("creation_verified") is not True
                or child.get("command_id") != command.id
                or child.get("intent_id") != command.args.get("handoff_intent_id")
                or event.get("intent_id") != command.args.get("handoff_intent_id")
                or child.get("expected_url") != contract["expected_url"]
            ):
                raise ValueError("PAGE_HANDOFF_CHILD_PROVENANCE_MISMATCH")
            actual, expected = urlsplit(result["url"]), urlsplit(contract["expected_url"])
            actual_query = parse_qs(actual.query, keep_blank_values=True)
            if (
                actual.username
                or actual.password
                or (actual.scheme, actual.netloc, actual.path)
                != (expected.scheme, expected.netloc, expected.path)
                or any(
                    actual_query.get(key) != value
                    for key, value in parse_qs(expected.query, keep_blank_values=True).items()
                )
                or ("source_url" in contract and (actual.fragment or actual_query !=
                    parse_qs(expected.query, keep_blank_values=True)))
            ):
                raise ValueError("PAGE_HANDOFF_CHILD_URL_MISMATCH")
        elif (
            command.op != "page_handoff"
            or command.args.get("mode") != "return_parent"
            or target != command.args.get("expected_target_id")
            or self.owned_family[self.current_target_id]["parent_target_id"] != target
            or set(claimed) != set(self.owned_family)
            or not (self.accepts_url(result.get("url")) or result.get("url") in self.observed_urls)
        ):
            raise ValueError("PAGE_HANDOFF_RETURN_MISMATCH")
        for item in family:
            location = urlsplit(item.get("url", ""))
            root = urlsplit(self.url)
            allowed = (location.scheme, location.netloc) == (root.scheme, root.netloc)
            if item.get("cross_origin") is True:
                expected = urlsplit(item.get("expected_url", ""))
                allowed = (
                    child_provenance_verified(item)
                    and (location.scheme, location.netloc, location.path) ==
                        (expected.scheme, expected.netloc, expected.path)
                    and not location.fragment
                    and parse_qs(location.query, keep_blank_values=True) ==
                        parse_qs(expected.query, keep_blank_values=True)
                )
            if (
                location.username
                or location.password
                or not allowed
            ):
                raise ValueError("PAGE_HANDOFF_FAMILY_URL_MISMATCH")
        self.last_handoff = {
            key: event.get(key)
            for key in (
                "status",
                "handoff_id",
                "command_id",
                "intent_id",
                "source_target_id",
                "target_id",
                "url",
            )
        }
        self.owned_family = claimed
        self.current_target_id = target
        self.current_url = result["url"]
        self.observed_urls.add(self.current_url)
        return True

    def cleanup_target_verified(self, proof):
        """仅认可同一页面族中曾核验且当前不活动的子页。"""
        if not isinstance(proof, dict):
            return False
        child = self.owned_family.get(proof.get("target_id"), {})
        return (
            child.get("parent_target_id")
            and child.get("creation_verified") is True
            and proof.get("intent_id") == child.get("intent_id")
            and proof.get("creation_fence_id") == child.get("creation_fence_id")
            and proof.get("verified_url") == child.get("url")
        )

    def apply_cleanup(self, command, result):
        if command.op != "close_owned_children" or result.get("error"):
            return
        targets = [row["target_id"] for row in command.args["targets"]]
        reported = result.get("closed_owned_target_ids")
        if reported != targets or result.get("root_target_id") != self.target_id:
            raise ValueError("OWNED_PAGE_CLEANUP_RECEIPT_MISMATCH")
        for target in reported:
            self.owned_family.pop(target, None)

    def enqueue_screenshot(self, args):
        """截图仅入队，复用JS公共截图队列；立即回执不等待像素。"""
        if self.status()["status"] != "connected":
            return {"accepted": False, "status": "pump_disconnected"}
        if not self.accepts_url(args.get("expectedUrl")):
            raise ValueError("MCP_REUSE_SCREENSHOT_URL_MISMATCH")
        file = Path(args.get("file", "")).resolve()
        if not file.is_relative_to(self.evidence_root) or file.suffix != ".jpg":
            raise ValueError("MCP_REUSE_EVIDENCE_PATH_OUTSIDE_ROOT")
        command = Command("screenshot_async", {**args, "file": str(file)})
        with self.lock:
            if self.closed:
                return {"accepted": False, "status": "pump_disconnected"}
            if self.active_upload:
                return {"accepted": False, "status": "upload_page_busy"}
            try:
                self.pending.put_nowait(command)
            except queue.Full:
                return {"accepted": False, "status": "dropped_busy"}
            self.evidence_files.update(
                str(file) + tail for tail in ("", ".tmp", ".json", ".json.tmp")
            )
            self.commands[command.id] = command
        return {
            "accepted": True,
            "id": command.id,
            "status": "pending",
            "metadata": str(file) + ".json",
        }

    def evidence_storage(self, value):
        """为公共ScreenshotQueue提供受限文件适配；只接受先前获准的截图文件。"""
        if not self.evidence_root:
            raise ValueError("MCP_REUSE_EVIDENCE_DISABLED")

        def checked(name):
            path = Path(name).resolve()
            if str(path) not in self.evidence_files or not path.is_relative_to(self.evidence_root):
                raise ValueError("MCP_REUSE_EVIDENCE_PATH_OUTSIDE_ROOT")
            return path

        file = checked(value.get("file", ""))
        operation = value.get("operation")
        if operation == "write":
            data = value.get("data", "")
            raw = (
                base64.b64decode(data, validate=True)
                if value.get("encoding") == "base64"
                else data.encode()
            )
            if len(raw) > 1048576:
                raise ValueError("MCP_REUSE_EVIDENCE_TOO_LARGE")
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(raw)
        elif operation == "rename":
            target = checked(value.get("target", ""))
            if str(file) != str(target) + ".tmp":
                raise ValueError("MCP_REUSE_EVIDENCE_RENAME_MISMATCH")
            file.replace(target)
        elif operation == "remove":
            file.unlink(missing_ok=True)
        else:
            raise ValueError("MCP_REUSE_EVIDENCE_OPERATION_INVALID")
        return {"ok": True}

    def next_command(self, target_id):
        """原 pump 领取一次，超时撤销的请求跳过；不会把丢回执指令重新入队。"""
        if target_id != self.target_id or not self.attached:
            raise ValueError("MCP_REUSE_PIN_MISMATCH")
        self.last_seen = time.monotonic()
        if self.closed:
            return {"stop": True}
        try:
            command = self.pending.get(timeout=self.poll_timeout)
        except queue.Empty:
            return {"stop": True} if self.closed else {"command": None}
        with self.lock:
            if self.closed:
                return {"stop": True}
            if command.cancelled:
                return {"command": None}
            command.claimed = True
        return {"command": {"id": command.id, "op": command.op, "args": command.args}}

    def reply(self, value):
        """只接收已领取请求的首次回执；迟到回执不复活超时请求。"""
        if value.get("target_id") != self.target_id:
            raise ValueError("MCP_REUSE_PIN_MISMATCH")
        self.last_seen = time.monotonic()
        with self.lock:
            command = self.commands.pop(value.get("id"), None)
            if command is None:
                late = self.handoff_commands.pop(value.get("id"), None)
                if (
                    late
                    and late.claimed
                    and late.cancelled
                    and isinstance(value.get("result"), dict)
                ):
                    if self.apply_handoff(late, value["result"]):
                        return {
                            "accepted": False,
                            "reconciled": True,
                            "reason": "late_handoff_fact_only",
                        }
                return {"accepted": False, "reason": "expired_or_already_replied"}
            if not command.claimed or not isinstance(value.get("result"), dict):
                self.commands[command.id] = command
                raise ValueError("MCP_REUSE_INVALID_REPLY")
            try:
                self.apply_handoff(command, value["result"])
                self.apply_cleanup(command, value["result"])
            except ValueError:
                self.commands[command.id] = command
                raise
            self.handoff_commands.pop(command.id, None)
            command.result = value["result"]
            if command.op == "screenshot_async" and command.result.get("accepted") is not True:
                file = Path(command.args["file"])
                metadata = Path(str(file) + ".json")
                metadata.parent.mkdir(parents=True, exist_ok=True)
                temporary = Path(str(metadata) + ".tmp")
                temporary.write_text(
                    json.dumps(
                        {
                            "id": command.id,
                            "file": str(file),
                            "event": command.args.get("event"),
                            "expectedUrl": command.args.get("expectedUrl"),
                            "status": "missing",
                            "reason": command.result.get(
                                "status", command.result.get("reason", "capture_not_accepted")
                            ),
                        },
                        ensure_ascii=False,
                    )
                )
                temporary.replace(metadata)
            observed_url = command.result.get("url")
            if isinstance(observed_url, str) and self.accepts_url(observed_url):
                self.current_url = observed_url
                self.observed_urls.add(observed_url)
                self.owned_family[self.current_target_id]["url"] = observed_url
            self.completed_count += 1
            command.done.set()
        return {"accepted": True}

    def stop(self):
        """请求 pump 正常退出；未领取动作明确撤销，已领取动作保留未知派发。"""
        with self.lock:
            self.closed = True
            if self.upload_process is not None and self.upload_process.poll() is None:
                self.upload_process.kill()
            for command in self.commands.values():
                command.cancelled = True
                command.result = {
                    "error": "MCP_REUSE_STOPPED",
                    **(
                        {"dispatched": None if command.claimed else False}
                        if command.op == "native_act"
                        else {}
                    ),
                }
                command.done.set()
            # 唤醒正在long-poll的原pump，让其收到stop回执后退出；不等下一次请求撞到关闭端口。
            try:
                self.pending.put_nowait(Command("stop", {}))
            except queue.Full:
                pass  # 队列已有请求时，领取处同样会先核对closed并返回stop。
            self.commands.clear()
            self.handoff_commands.clear()
            self.handoff_intents.clear()

    def handler_class(self):
        """生成只在 loopback 服务使用的处理器；不记录请求正文与 token。"""
        broker = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                if self.path == "/mcp/bootstrap":
                    try:
                        size = int(self.headers.get("Content-Length", "0"))
                        if not 0 < size <= 2048:
                            raise ValueError("MCP_REUSE_INVALID_BODY_SIZE")
                        value = json.loads(self.rfile.read(size))
                        if not isinstance(value, dict):
                            raise ValueError("MCP_REUSE_OBJECT_REQUIRED")
                        return self.send_json(200, broker.take_bootstrap(value))
                    except (ValueError, TypeError):
                        return self.send_json(403, {"error": "bootstrap_denied"})
                token = self.headers.get("x-runner-token", "")
                if not hmac.compare_digest(token, broker.token):
                    return self.send_json(403, {"error": "forbidden"})
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 2097152:
                        raise ValueError("MCP_REUSE_INVALID_BODY_SIZE")
                    value = json.loads(self.rfile.read(size))
                    if not isinstance(value, dict):
                        raise ValueError("MCP_REUSE_OBJECT_REQUIRED")
                    if self.path == "/":
                        result = broker.dispatch(value.get("op"), value.get("args", {}))
                    elif self.path == "/mcp/hello":
                        result = broker.hello(value)
                    elif self.path == "/mcp/next":
                        result = broker.next_command(value.get("target_id"))
                    elif self.path == "/mcp/reply":
                        result = broker.reply(value)
                    elif self.path == "/mcp/upload-rpc":
                        result = broker.upload_rpc(value)
                    elif self.path == "/mcp/upload-authorize":
                        result = broker.upload_authorize(value)
                    elif self.path == "/mcp/evidence":
                        result = broker.evidence_storage(value)
                    elif self.path in {"/mcp/goodbye", "/mcp/stop"}:
                        broker.stop()
                        result = {"stopped": True}
                    else:
                        return self.send_json(404, {"error": "not_found"})
                    self.send_json(200, result)
                except (ValueError, TypeError, TimeoutError) as error:
                    self.send_json(400, {"error": type(error).__name__, "reason": str(error)[:120]})

            def send_json(self, code, value):
                raw = json.dumps(value, ensure_ascii=False).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                try:
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # 客户端已超时；原命令状态不改为未派发，也不重放。

        return Handler

    def server(self):
        """仅绑定随机本机端口，主进程管理明确停止，不接触用户浏览器。"""
        server = ThreadingHTTPServer(("127.0.0.1", 0), self.handler_class())
        self.upload_endpoint = f"http://127.0.0.1:{server.server_address[1]}"
        return server
