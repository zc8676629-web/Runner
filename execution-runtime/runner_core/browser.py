"""复用现有浏览器工作进程，传输观察、等待及受控动作请求。

产品适配器提供页面脚本；本层核对对象和可信页面族，仅按显式交接使用已证明子页，
不自动重连、扫描同站标签或激活窗口。"""

import json
import os
import re
import time
import urllib.request
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlsplit

from .engine import Blocked, digest
from .javascript_expression import expression_source
from .page_handoff import child_provenance_verified
from .projects import load_project
from .rpc_transport import RpcTransportError, read_rpc_json, worker_error


def _task_tab_busy(error):
    """识别 worker 对同租约只读请求的明确排队拒绝。"""
    diagnostic = error.diagnostic
    if diagnostic["http_status"] != 500 or diagnostic["body_truncated"]:
        return False
    try:
        response = json.loads(diagnostic["body_excerpt"])
    except ValueError:
        return False
    return isinstance(response, dict) and response.get("reason") == "task_tab_busy"


def navigation_entry_ready(step, snapshot):
    """Route identity is not evidence that an SPA action has rendered yet.

    Only observations are used here. The engine still re-observes, applies its
    guards, chooses among fresh candidates, and owns every actual interaction.
    """
    if not snapshot.get("identity_ok"):
        return None
    if step is None:
        return "no_remaining_action"
    if any(
        snapshot.get(key)
        for key in (
            "error",
            "contract_error",
            "product_validation_block",
            "wait_path_mismatch",
            "interrupt",
        )
    ):
        return "explicit_diagnostic"
    if step.get("op") == "wait":
        return "engine_owned_wait"
    if snapshot.get("after"):
        return "postcondition_observed"
    if snapshot.get("ready") and snapshot.get("candidates"):
        return "fresh_actionable_candidates"
    return None


def _binding_from_status(state):
    """只把已知worker协议字段转成页面族，不扫描或猜测同站标签。"""
    if isinstance(state.get("page_binding"), dict):
        return deepcopy(state["page_binding"])
    pin = state.get("execution_pin", {})
    anchor = state.get("execution_anchor", {})
    active = pin.get("target_id") or pin.get("page_id")
    pages = [
        page
        for page in state.get("pages", [])
        if page.get("target_id", page.get("page_id")) == active
    ]
    if len(pages) != 1:
        return None
    return {
        "active_target_id": active,
        "root_target_id": anchor.get("target_id"),
        "family": deepcopy(state.get("owned_page_family")),
        "url": pages[0].get("url"),
        "last_handoff": deepcopy(state.get("last_handoff")),
    }


def _binding_key(binding):
    if not isinstance(binding, dict) or not isinstance(binding.get("family"), list):
        return None
    family = binding["family"]
    if not family or any(
        not isinstance(item, dict) or not isinstance(item.get("target_id"), str) for item in family
    ):
        return None
    if len({item["target_id"] for item in family}) != len(family):
        return None
    return {
        "active_target_id": binding.get("active_target_id"),
        "root_target_id": binding.get("root_target_id"),
        "url": binding.get("url"),
        "family": sorted(family, key=lambda item: item["target_id"]),
    }


def page_binding_matches(expected, observed):
    """精确核对可信页面族的active/root、URL及完整成员证明；不接受双缺失。"""
    left, right = _binding_key(expected), _binding_key(observed)
    return left is not None and right is not None and left == right


def _return_candidate(snapshot, environment):
    binding = _binding_key(snapshot.get("page_binding"))
    if binding is None or not isinstance(snapshot.get("token"), str) or not snapshot["token"]:
        return None
    rows = {row["target_id"]: row for row in binding["family"]}
    active, root = binding["active_target_id"], binding["root_target_id"]
    child = rows.get(active)
    if (
        not child
        or active == root
        or root not in rows
        or rows[root].get("parent_target_id") is not None
    ):
        return None
    parent = child.get("parent_target_id")
    if parent not in rows or parent == active or child.get("opener_target_id") != parent:
        return None
    if (
        not child_provenance_verified(child)
        or child.get("creation_verified") is not True
        or any(not child.get(key) for key in ("creation_fence_id", "command_id", "intent_id"))
    ):
        return None
    seen, current = set(), active
    while current != root:
        if current in seen or current not in rows:
            return None
        seen.add(current)
        current = rows[current].get("parent_target_id")
    if binding["url"] != snapshot.get("url") or child.get("url") != snapshot.get("url"):
        return None
    origin = urlsplit(environment)
    for row in rows.values():
        parsed = urlsplit(row.get("url", ""))
        if row.get("cross_origin") is True:
            if (
                row is rows[root]
                or row.get("lineage") != "guarded_background_create"
                or not child_provenance_verified(row)
                or row.get("url") != row.get("expected_url")
            ):
                return None
            continue
        if (
            parsed.username
            or parsed.password
            or (parsed.scheme, parsed.netloc) != (origin.scheme, origin.netloc)
        ):
            return None
    material = {"binding": binding, "token": snapshot["token"], "source": active, "parent": parent}
    return {
        "id": "page-return-" + digest(material),
        "label": "返回已记录父页面",
        "kind": "switch_page",
        "target_type": "page_handoff",
        "source_target_id": active,
        "expected_target_id": parent,
        "root_target_id": root,
        "observation_token": snapshot["token"],
    }


def _owned_child_path_allowed(state, page, environment):
    """仅已证明页面族的active child可越过根路径前缀；root仍须处于原环境内。"""
    if "page_handoff" not in state.get("capabilities", []):
        return False
    binding = _binding_from_status(state)
    pin = state.get("execution_pin", {})
    if (
        not isinstance(binding, dict)
        or not pin.get("target_id")
        or pin["target_id"] != binding.get("active_target_id")
        or page.get("target_id", page.get("page_id")) != pin["target_id"]
        or state.get("execution_anchor", {}).get("target_id") != binding.get("root_target_id")
        or state.get("execution_anchor", {}).get("closed") is True
    ):
        return False
    candidate = _return_candidate(
        {"token": "readonly-preflight", "url": page.get("url"), "page_binding": binding},
        environment,
    )
    if candidate is None:
        return False
    root_row = next(
        row for row in binding["family"] if row["target_id"] == binding["root_target_id"]
    )
    try:
        root, allowed = urlsplit(root_row["url"]), urlsplit(environment)
        prefix = allowed.path.rstrip("/")
        return (
            (root.scheme, root.netloc) == (allowed.scheme, allowed.netloc)
            and not root.username
            and not root.password
            and (not prefix or root.path == prefix or root.path.startswith(prefix + "/"))
        )
    except (ValueError, TypeError):
        return False


class ExistingSession:
    """现有浏览器会话适配器；负责 RPC 传输、身份核对和产品钩子的调用。"""

    def __init__(self, plan, state_file, task_binding=None):
        """读取产品配置及页面观察脚本，保存计划起始地址。"""
        self.plan, self.state_file = plan, Path(state_file)
        self._named_preview_plan_hash = digest(plan)
        binding_file = os.environ.get("RUNNER_TASK_BINDING_FILE")
        if task_binding is None and binding_file:
            task_binding = json.loads(Path(binding_file).read_text())
        self.task_scope = (
            {key: task_binding[key] for key in ("pool_id", "task_id", "target_id", "lease_id")}
            if task_binding
            else None
        )
        self.project = load_project(plan.get("project_id", "example"))
        self.header = self.project.config["transport_header"]
        script_reader = getattr(self.project.adapter, "browser_script", None)
        self.script = expression_source(
            script_reader()
            if callable(script_reader)
            else self.project.adapter.script_path.read_text(encoding="utf-8")
        )
        self.before = plan["start_url"]
        self.origin_scope = None
        origin_task = plan.get("managed_origin_tab")
        if origin_task is not None:
            if (
                self.task_scope
                or not isinstance(origin_task, dict)
                or set(origin_task) != {"task_id", "lease_id"}
                or any(
                    not isinstance(v, str) or not re.fullmatch(r"[\w.-]{1,160}", v)
                    for v in origin_task.values()
                )
            ):
                raise Blocked("MANAGED_TAB_PLAN_INVALID")

    def _encode_payload(self, payload):
        """所有观察、动作及页面等待都使用同一个不可变租约身份。"""
        scope = getattr(self, "task_scope", None)
        if scope:
            payload = {**payload, "task_scope": scope}
        origin_scope = getattr(self, "origin_scope", None)
        if origin_scope:
            payload = {**payload, "origin_scope": origin_scope}
        return json.dumps(payload).encode()

    def _origin_control(self, operation, args):
        """租约控制请求不套用目标作用域；目标 RPC 则统一带不可变租约身份。"""
        connection = json.loads(self.state_file.read_text())
        request = urllib.request.Request(
            "http://127.0.0.1:" + str(connection["port"]) + "/",
            data=json.dumps({"op": operation, "args": args}).encode(),
            headers={self.header: connection["token"], "Content-Type": "application/json"},
        )
        reply = read_rpc_json(request, timeout=8, operation=operation)
        if reply.get("error"):
            raise Blocked("MANAGED_TAB_WORKER_ERROR: " + str(reply.get("reason", reply["error"])))
        return reply

    def _named_preview_scope(self):
        """绑定真实运行目录及队列租约，重复slug或不同run不能复用别人的窗口。"""
        run_dir = getattr(self, "run_dir", None)
        if run_dir is None:
            raise Blocked("NAMED_PREVIEW_RUN_SCOPE_REQUIRED")
        root_target = getattr(self, "execution_target_id", None)
        if not root_target:
            raise Blocked("NAMED_PREVIEW_ROOT_SCOPE_REQUIRED")
        scope = {
            "run_dir": str(Path(run_dir).resolve()),
            "plan_hash": (getattr(self, "_named_preview_plan_hash", None) or digest(self.plan)),
            "root_target_id": root_target,
            "task_scope": self.task_scope,
        }
        return "preview-" + digest(scope)[:48]

    def close_named_preview(self):
        """通过原worker恢复本任务hook并安全回收预览；未知或未保存子页保留。"""
        if not any(step.get("named_preview") for step in self.plan.get("steps", [])):
            return None
        return self._handoff_rpc(
            "named_preview",
            {
                "version": 1,
                "mode": "release",
                "task_id": self._named_preview_scope(),
            },
            timeout=12,
        )

    def close_origin_tab(self):
        """完成后仅让持有原连接的 worker 回收本租约自建页；草稿或未知状态留存。"""
        return self._origin_control("release_origin_task", {"scope": self.origin_scope})

    def preflight(self):
        """只读确认原工作进程、绑定标签页和原生动作能力仍可用。"""
        if self.plan.get("managed_origin_tab") and self.origin_scope is None:
            scope = dict(self.plan["managed_origin_tab"])
            self._origin_control(
                "acquire_origin_task",
                {
                    "scope": scope,
                    "request": {
                        "product_id": self.plan["project_id"],
                        "url": self.plan["start_url"],
                        "platform": self.plan.get("inputs", {}).get("platform"),
                    },
                },
            )
            self.origin_scope = scope
        connection = json.loads(self.state_file.read_text())
        req = urllib.request.Request(
            "http://127.0.0.1:" + str(connection["port"]) + "/",
            data=self._encode_payload({"op": "status", "args": {}}),
            headers={
                self.header: connection["token"],
                "Content-Type": "application/json",
            },
        )
        try:
            # 外域新页注册最多等待5秒，调用方须覆盖该边界，不能先超时再误判连接失败。
            status_timeout = 7 if self.origin_scope else 2
            state = read_rpc_json(req, timeout=status_timeout, operation="preflight.status")
        except TimeoutError:
            # 旧 status 接口会等待所有标签页标题；无关页面卡住时，
            # 改做本产品的只读探测。工作进程仍要求目标标签页唯一匹配。
            expression = "({url:location.href,title:document.title})"
            fallback = urllib.request.Request(
                "http://127.0.0.1:" + str(connection["port"]) + "/",
                data=self._encode_payload(
                    {
                        "op": "eval",
                        "args": {"match": self.plan["environment"], "expr": expression},
                    }
                ),
                headers={
                    self.header: connection["token"],
                    "Content-Type": "application/json",
                },
            )
            probe = read_rpc_json(fallback, timeout=5, operation="preflight.fallback")
            page = probe.get("result", {})
            if (
                probe.get("error")
                or not isinstance(page, dict)
                or not page.get("url", "").startswith(self.plan["environment"])
            ):
                raise worker_error(
                    "PROJECT_TAB_PROBE_FAILED",
                    probe,
                    fallback,
                    operation="preflight.fallback",
                )
            state = {
                "status": "connected",
                "pages": [page],
                "capabilities": connection.get("capabilities", []),
            }
        if state.get("status") != "connected":
            raise Blocked("EXISTING_SESSION_DISCONNECTED: no automatic reconnect")
        pin = state.get("execution_pin")
        if "pinned_page" in state.get("capabilities", []) and not pin:
            raise Blocked("ORIGINAL_EXECUTION_TAB_NOT_BOUND")
        if pin and pin.get("closed"):
            raise Blocked("ORIGINAL_EXECUTION_TAB_CLOSED: no automatic reassignment")
        pages = [
            page
            for page in state.get("pages", [])
            if (
                page["url"].startswith(self.plan["environment"])
                or _owned_child_path_allowed(state, page, self.plan["environment"])
            )
            and (not pin or page.get("page_id") == pin.get("page_id"))
        ]
        if pin and not pages:
            raise Blocked("ORIGINAL_EXECUTION_TAB_MISSING: no automatic reassignment")
        if len(pages) != 1:
            raise Blocked("PROJECT_TAB_NOT_UNIQUE")
        self.capabilities = set(state.get("capabilities", []))
        self.execution_target_id = (pin or {}).get("target_id")
        display_permission = getattr(self, "window_display_permission", None)
        if display_permission and display_permission.get("activate_pinned_target"):
            if not self.execution_target_id or "native_display_activation" not in self.capabilities:
                raise Blocked("WINDOW_DISPLAY_WORKER_UPGRADE_REQUIRED")
            anchor = state.get("execution_anchor", {}).get("target_id")
            if anchor and anchor != self.execution_target_id:
                raise Blocked("WINDOW_DISPLAY_ORIGINAL_PIN_REQUIRED")
        if "native_act" not in self.capabilities:
            raise Blocked("NATIVE_WORKER_REQUIRED_BEFORE_START")
        # 箭头和首尾键只由声明滑块能力的新worker处理；旧连接在任何步骤派发前拒绝。
        range_keys = ("ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End")
        if (
            any(
                step.get("op") == "key"
                and {
                    **self.plan.get("inputs", {}),
                    **step.get("input_overrides", {}),
                }.get(step.get("input"))
                in range_keys
                for step in self.plan.get("steps", [])
            )
            and "native_range_keys" not in self.capabilities
        ):
            raise Blocked("RANGE_KEY_WORKER_UPGRADE_REQUIRED")
        # 队列领取前只持有 actions 形式的 spec；正式 run 会用编译后的 steps 再预检。
        if any(step.get("op") == "upload" for step in self.plan.get("steps", [])):
            if "native_upload" not in self.capabilities:
                raise Blocked("UPLOAD_WORKER_UPGRADE_REQUIRED")
        if any(
            step.get("page_handoff") or step.get("op") == "switch_page"
            for step in self.plan.get("steps", [])
        ):
            if "page_handoff" not in self.capabilities:
                raise Blocked("PAGE_HANDOFF_WORKER_UPGRADE_REQUIRED")
        if any(
            step.get("page_handoff", {}).get("mode") == "new_child"
            for step in self.plan.get("steps", [])
        ) and self.plan.get("browser_policy", {}).get("background_new_tabs"):
            if not {"background_page_handoff", "owned_page_cleanup"} <= self.capabilities:
                raise Blocked("BACKGROUND_PAGE_HANDOFF_WORKER_UPGRADE_REQUIRED")
        if any(step.get("named_preview") for step in self.plan.get("steps", [])):
            if not {"named_preview_v1", "named_preview_safe_cleanup_v1"} <= self.capabilities:
                raise Blocked("NAMED_PREVIEW_WORKER_UPGRADE_REQUIRED")
        if state.get("browser_engine") == "webkit":
            download_dir = Path(state["downloadPolicy"]["directory"]).resolve()
            if any(
                step.get("download")
                and Path(step["download"]["directory"]).resolve() != download_dir
                for step in self.plan.get("steps", [])
            ):
                raise Blocked("WEBKIT_DOWNLOAD_DIRECTORY_MISMATCH")
        return {
            "status": state["status"],
            "page_count": len(pages),
            "page_url": pages[0]["url"],
            **(
                {"page_binding": _binding_from_status(state)}
                if "page_handoff" in self.capabilities
                else {}
            ),
        }

    def entry_guard_eval(self, current_url, expression, *, timeout=12):
        """经现有pin与任务租约读取入口状态或导航一次，不建立连接或激活页面。"""
        result = self._handoff_rpc("eval", {"match": current_url, "expr": expression}, timeout)
        value = result.get("result")
        if not isinstance(value, dict):
            raise Blocked("ENTRY_GUARD_INVALID_PAGE_FACTS")
        return value

    def close_owned_children(self, state, out):
        """仅在路线完成并已返回root后，经原worker关闭本任务创建且核验过的子页。"""
        if state.get("status") != "completed":
            raise Blocked("OWNED_PAGE_CLEANUP_REQUIRES_COMPLETED_ROUTE")
        events = state.get("page_handoffs", [])
        born = [event for event in events if event.get("status") == "bound"]
        if not born:
            return {"closed_owned_target_ids": []}
        targets = []
        for event in born:
            target = event["target_id"]
            returns = [
                item
                for item in events
                if item.get("status") == "returned_parent"
                and item.get("source_target_id") == target
            ]
            if not returns:
                raise Blocked("OWNED_PAGE_CLEANUP_RETURN_NOT_VERIFIED")
            row = next(item for item in returns[-1]["family"] if item["target_id"] == target)
            proof = next(item for item in event["family"] if item["target_id"] == target)
            targets.append(
                {
                    "target_id": target,
                    "intent_id": proof["intent_id"],
                    "creation_fence_id": proof["creation_fence_id"],
                    "verified_url": row["url"],
                }
            )
        from .engine import atomic_json

        path = Path(out) / "browser-cleanup.json"
        record = {"status": "armed", "targets": targets, "plan_hash": digest(self.plan)}
        atomic_json(path, record)
        try:
            result = self._handoff_rpc("close_owned_children", {"targets": targets}, 12)
            record.update(status="completed", result=result)
            atomic_json(path, record)
            return result
        except Exception:
            record["status"] = "result_unknown"
            atomic_json(path, record)
            raise

    def ensure_bound_page(self, current_url):
        """必要时在原标签页切换到已绑定方案，并等待目标动作实际就绪。"""
        identity = self.plan.get("initial_identity")
        if not identity:
            return
        if identity["url"] == current_url:
            if self.plan.get("navigation_policy", {}).get("allow_exact_sidebar_search") is True:
                recover = getattr(self.project.adapter, "recover_current_reference_identity", None)
                if not callable(recover):
                    raise Blocked("REFERENCE_NAVIGATION_NOT_SUPPORTED")
                recover(self, current_url, identity)
            return
        proof = getattr(self.project.adapter, "proof_identity_matches", None)
        if callable(proof) and proof(self.plan, identity, current_url, self.plan.get("inputs", {})):
            entry = getattr(self, "navigation_entry_step", None) or self.plan["steps"][0]
            snap = self.request("observe", entry, identity)
            matcher = getattr(self.project.adapter, "navigation_identity_matches", None)
            if (
                snap.get("url") == current_url
                and snap.get("identity_ok") is True
                and callable(matcher)
                and matcher(identity, snap.get("identity") or {}) is True
            ):
                return
            raise Blocked("BOUND_PAGE_IDENTITY_MISMATCH")
        readonly = getattr(
            self.project.adapter,
            "allows_readonly_navigation",
            lambda step: step["op"] == "wait",
        )
        if any(not readonly(step) for step in self.plan["steps"]):
            raise Blocked("CHECK_REFERENCE_CANNOT_NAVIGATE_WRITE_ROUTE")
        if not identity["url"].startswith(self.plan["environment"]):
            raise Blocked("BOUND_PAGE_OUTSIDE_ENVIRONMENT")
        switch = getattr(self.project.adapter, "switch_existing_reference", None)
        if not callable(switch):
            raise Blocked("REFERENCE_NAVIGATION_NOT_SUPPORTED")
        switch(self, current_url, identity)
        deadline = time.monotonic() + 30
        entry_step = getattr(self, "navigation_entry_step", self.plan["steps"][0])
        # 已完成路线没有后续动作，也仍需读取对象身份；
        # 不为通过就绪检查而虚构输入或成功条件。
        observation_step = entry_step or self.plan["steps"][0]
        identity_seen = False
        observations = 0
        while time.monotonic() < deadline:
            if self.preflight()["page_url"] == identity["url"]:
                try:
                    snap = self.request("observe", observation_step, identity)
                except Blocked:
                    snap = {}
                observations += 1
                identity_seen = bool(snap.get("identity_ok"))
                readiness = {
                    "step": entry_step.get("id") if entry_step else None,
                    "identity_ok": identity_seen,
                    "ready": bool(snap.get("ready")),
                    "after": bool(snap.get("after")),
                    "candidate_count": len(snap.get("candidates") or []),
                    "wait_diagnostic": snap.get("wait_diagnostic"),
                    "observations": observations,
                    "condition": navigation_entry_ready(entry_step, snap),
                }
                attempt = getattr(self, "reference_navigation_attempt", None)
                if attempt is not None:
                    attempt["entry_readiness"] = readiness
                if readiness["condition"]:
                    if getattr(self, "last_navigation", None) is not None:
                        self.last_navigation["entry_readiness"] = readiness
                    return
            time.sleep(0.2)
        if identity_seen:
            raise Blocked(
                "BOUND_PAGE_ACTION_NOT_READY: reference identity rendered but current action did not"
            )
        raise Blocked("BOUND_PAGE_NAVIGATION_TIMEOUT")

    def same_tab_destinations(self, step, identity):
        """读取产品声明的同标签页落点，供观察和结果校验共用。"""
        resolve = getattr(self.project.adapter, "same_tab_destinations", None)
        return tuple(resolve(self.plan, step, identity)) if resolve else ()

    def same_tab_resume(self, prior, current_url):
        """恢复仅接受已记录的原标签与已核验页面，或在途步骤的声明落点。"""
        if prior.get("plan_hash") != digest(self.plan):
            return False
        if not self.execution_target_id or prior.get("same_tab_target_id") != self.execution_target_id:
            raise Blocked("SAME_TAB_ORIGINAL_TARGET_REQUIRED")
        identity = prior.get("identity") or {}
        if current_url == identity.get("url"):
            return True
        index = prior.get("index", -1)
        if not 0 <= index < len(self.plan["steps"]):
            return False
        step = self.plan["steps"][index]
        record = prior.get("actions", {}).get(step["id"], {})
        return (
            record.get("status") in {"armed", "dispatched", "uncertain"}
            and current_url in self.same_tab_destinations(step, identity)
        )

    def same_tab_result_matches(self, step, identity, snapshot):
        """仅接纳同源、实际显示且由产品确认的目标页身份。"""
        observed = snapshot.get("identity") or {}
        return (
            snapshot.get("url") in self.same_tab_destinations(step, identity)
            and observed.get("url") == snapshot.get("url")
            and observed.get("origin") == identity.get("origin")
            and observed.get("project_id") == identity.get("project_id")
            and observed.get("platform") == identity.get("platform")
        )

    def request(self, mode, step, identity, **extra):
        """向现有工作进程发送一次请求，并把产品脚本、输入与对象身份一起绑定。"""
        connection = json.loads(self.state_file.read_text())
        # 创建会改变详情 URL，因此只在创建结果核查时允许观察环境内新地址。
        # 其余动作仍固定原对象身份；已经点过创建时只查结果，不重新点击。
        creation_reconcile = (
            mode == "observe"
            and step.get("after") == "created"
            and step.get("dispatch_state") in {"armed", "dispatched", "uncertain"}
        )
        handoff_reconcile = (
            mode == "observe"
            and step.get("page_handoff")
            and step.get("dispatch_state") in {"armed", "dispatched", "uncertain"}
        )
        if handoff_reconcile and not step.get("handoff_intent_id"):
            raise Blocked("PAGE_HANDOFF_PERSISTED_INTENT_REQUIRED")
        destinations = (
            self.same_tab_destinations(step, identity)
            if mode == "observe" and step.get("dispatch_state") in {"armed", "dispatched", "uncertain"}
            else ()
        )
        observation_identity = None if creation_reconcile or handoff_reconcile else identity
        args = {
            "mode": mode,
            "step": step,
            "identity": observation_identity,
            "inputs": {**self.plan["inputs"], **step.get("input_overrides", {})},
            "environment": self.plan["environment"],
            "start_url": self.before,
            **({"same_tab_destinations": destinations} if destinations else {}),
            **({"source_identity": identity} if creation_reconcile and identity else {}),
            **extra,
            **(
                {"named_preview_task_id": self._named_preview_scope()}
                if any(item.get("named_preview") for item in self.plan.get("steps", []))
                else {}
            ),
        }
        expr = "(" + self.script + ")(" + json.dumps(args, ensure_ascii=False) + ")"
        from .page_events import wrap_observation

        expr = wrap_observation(expr, self.plan.get("wait_policy", {}), mode)
        match_url = observation_identity["url"] if observation_identity else self.plan["environment"]
        if handoff_reconcile and any(
            item.get("page_handoff", {}).get("source_url") for item in self.plan["steps"]
        ):
            binding = _binding_from_status(self._handoff_rpc("status", {}, 7))
            if not binding or not binding.get("url"):
                raise Blocked("PAGE_HANDOFF_WORKER_BINDING_INVALID")
            match_url = binding["url"]
        if creation_reconcile:
            # 创建后的恢复连接可能直接绑定新详情页，旧入口不在本次MCP地址履历中。
            match_url = connection.get("url", self.plan["environment"])
            uses_same_tab = getattr(self.project.adapter, "uses_same_tab_navigation", None)
            if uses_same_tab and uses_same_tab(self.plan):
                match_url = self.plan["environment"]
        if destinations:
            match_url = self.plan["environment"]
        req = urllib.request.Request(
            "http://127.0.0.1:" + str(connection["port"]) + "/",
            data=self._encode_payload(
                {
                    "op": "eval",
                    "args": {
                        "match": match_url,
                        "expr": expr,
                    },
                }
            ),
            headers={
                self.header: connection["token"],
                "Content-Type": "application/json",
            },
        )
        # 导航可能销毁正在读取的执行上下文。只重读观察，绝不重派发动作；
        # 持续失败、其他错误和guard均保留原始阻塞及诊断。
        # 观察脚本可能包含有界接口读取，生成繁忙时单次
        # RPC 预算可能不够；观察是只读的，超时后重读同一次观察，绝不重派发动作。
        observe_timeout = 25 if mode == "observe" else 12
        observation_deadline = time.monotonic() + observe_timeout
        for attempt in range(3):
            try:
                data = read_rpc_json(req, timeout=observe_timeout, operation="eval." + mode)
            except TimeoutError:
                if mode != "observe" or attempt >= 1:
                    raise RpcTransportError(
                        "RPC_TIMEOUT",
                        operation="eval." + mode,
                        http_status=None,
                        body=b"",
                        request=req,
                    ) from None
                time.sleep(0.5)
                continue
            except RpcTransportError as error:
                if mode == "observe" and _task_tab_busy(error):
                    self._page_event_retry_at = time.monotonic() + 5
                    # 上次页面事件读取还在 worker 内收尾，等待原租约空闲后再观察。
                    while time.monotonic() < observation_deadline:
                        time.sleep(0.5)
                        try:
                            data = read_rpc_json(
                                req, timeout=observe_timeout, operation="eval." + mode
                            )
                            break
                        except RpcTransportError as queued:
                            if not _task_tab_busy(queued):
                                raise
                    else:
                        raise
                    break
                # worker也可能用HTTP 500回传导航中的上下文销毁；只重读observe。
                diagnostic = error.diagnostic
                try:
                    body = json.loads(diagnostic.get("body_excerpt", ""))
                except (TypeError, ValueError):
                    body = {}
                reason = str(body.get("reason", "")) if isinstance(body, dict) else ""
                context_lost = any(
                    marker in reason
                    for marker in (
                        "Execution context was destroyed",
                        "Cannot find context with specified id",
                    )
                )
                if (
                    mode != "observe"
                    or diagnostic.get("http_status") != 500
                    or not context_lost
                    or attempt == 2
                ):
                    raise
                time.sleep(0.2)
                continue
            reason = str(data.get("reason", "")) if isinstance(data, dict) else ""
            transient = any(
                marker in reason
                for marker in (
                    "Execution context was destroyed",
                    "Cannot find context with specified id",
                )
            )
            if mode != "observe" or not data.get("error") or not transient or attempt == 2:
                break
            time.sleep(0.2)
        if data.get("error"):
            raise worker_error("BROWSER_SESSION_ERROR", data, req, operation="eval." + mode)
        snapshot = data["result"]
        if isinstance(snapshot, dict):
            snapshot = dict(snapshot)
            snapshot.pop("page_binding", None)  # DOM结果不能冒充worker的可信页面族。
            if "page_binding" in data:
                if not isinstance(data["page_binding"], dict):
                    raise Blocked("PAGE_HANDOFF_WORKER_BINDING_INVALID")
                snapshot["page_binding"] = deepcopy(data["page_binding"])
        return snapshot

    def observe(self, step, identity):
        """读取当前步骤的页面事实，必要时将已有方案引用绑定到状态。"""
        snapshot = self.request("observe", step, identity)
        if step.get("download") is not None:
            from .downloads import observe_download

            snapshot = observe_download(self, step, snapshot)
        if step.get("op") == "switch_page":
            candidate = _return_candidate(snapshot, self.plan["environment"])
            diagnostic = snapshot.get("wait_diagnostic", {})
            ready = (
                snapshot.get("ready") is True
                and snapshot.get("identity_ok") is True
                and snapshot.get("before_ok", diagnostic.get("before_ok")) is True
                and snapshot.get("page_ready", diagnostic.get("page_ready")) is True
                and diagnostic.get("route_ok") is not False
                and not any(snapshot.get(key) for key in ("contract_error", "error", "interrupt"))
            )
            snapshot["candidates"] = [candidate] if candidate and ready else []
            snapshot["ready"] = bool(candidate and ready)
        return snapshot

    def _handoff_rpc(self, op, args, timeout):
        connection = json.loads(self.state_file.read_text())
        request = urllib.request.Request(
            "http://127.0.0.1:" + str(connection["port"]) + "/",
            data=self._encode_payload({"op": op, "args": args}),
            headers={self.header: connection["token"], "Content-Type": "application/json"},
        )
        result = read_rpc_json(request, timeout=timeout, operation=op)
        if not isinstance(result, dict) or result.get("error"):
            error = worker_error("PAGE_HANDOFF_WORKER_ERROR", result, request, operation=op)
            if (
                op == "page_handoff"
                and isinstance(result, dict)
                and result.get("dispatched") is False
            ):
                return {
                    "dispatched": False,
                    "reason": "PAGE_HANDOFF_NOT_DISPATCHED",
                    "transport_error": error.diagnostic,
                }
            raise error
        return result

    def recover_orphaned_navigation(self, expected_url, *, no_unknown_business_submission):
        """显式清理当前原pin的匿名孤儿导航；调用者须先持环境锁并核清未知提交。

        本方法不重连或切换页面；安全条件、版本锚点不满足时返回明确拒绝。
        结果未知不得重放，须重新只读核对页面和在途业务。
        """
        if no_unknown_business_submission is not True:
            raise Blocked("NAVIGATION_RECOVERY_UNKNOWN_SUBMISSION_NOT_CLEARED")
        if not isinstance(expected_url, str):
            raise Blocked("NAVIGATION_RECOVERY_URL_REQUIRED")
        target = urlsplit(expected_url)
        environment = urlsplit(self.plan["environment"])
        if (target.scheme, target.netloc) != (environment.scheme, environment.netloc) or (
            target.username is not None or target.password is not None
        ):
            raise Blocked("NAVIGATION_RECOVERY_WRONG_ORIGIN")
        state = self._handoff_rpc("status", {}, timeout=7)
        pin = state.get("execution_pin") or {}
        anchor = state.get("execution_anchor") or {}
        target_id = pin.get("target_id") or pin.get("page_id")
        pages = [
            p for p in state.get("pages", []) if p.get("target_id", p.get("page_id")) == target_id
        ]
        if (
            state.get("status") != "connected"
            or "navigation_recovery" not in state.get("capabilities", [])
            or not target_id
            or pin.get("closed")
            or anchor.get("target_id") != target_id
            or len(pages) != 1
            or pages[0].get("url") != expected_url
        ):
            raise Blocked("NAVIGATION_RECOVERY_PIN_OR_CAPABILITY_MISMATCH")
        return self._handoff_rpc(
            "native_act",
            {
                "match": expected_url,
                "operation": "recover_navigation",
                "navigationRecovery": {
                    "version": "orphaned_navigation_v1",
                    "target_id": target_id,
                    "expected_url": expected_url,
                    "no_unknown_business_submission": True,
                },
            },
            timeout=12,
        )

    def _return_parent(self, step, target, snapshot, identity):
        if "page_handoff" not in getattr(self, "capabilities", set()):
            raise Blocked("PAGE_HANDOFF_WORKER_UPGRADE_REQUIRED")
        intent = step.get("_handoff_intent_id")
        if not isinstance(intent, str) or not intent:
            raise Blocked("PAGE_HANDOFF_PERSISTED_INTENT_REQUIRED")
        candidate = _return_candidate(snapshot, self.plan["environment"])
        if (
            not candidate
            or candidate["id"] != target
            or not snapshot.get("ready")
            or not snapshot.get("identity_ok")
        ):
            return {"dispatched": False, "reason": "PAGE_HANDOFF_LOGICAL_TARGET_STALE"}
        try:
            status = self._handoff_rpc("status", {}, 2)
        except RpcTransportError as error:
            return {
                "dispatched": False,
                "reason": "PAGE_HANDOFF_STATUS_UNAVAILABLE",
                "transport_error": error.diagnostic,
            }
        if (
            status.get("status") != "connected"
            or "page_handoff" not in status.get("capabilities", [])
            or not page_binding_matches(_binding_from_status(status), snapshot.get("page_binding"))
        ):
            return {"dispatched": False, "reason": "PAGE_HANDOFF_BINDING_CHANGED"}
        try:
            return self._handoff_rpc(
                "page_handoff",
                {
                    "match": snapshot["url"],
                    "mode": "return_parent",
                    "source_target_id": candidate["source_target_id"],
                    "expected_target_id": candidate["expected_target_id"],
                    "handoff_intent_id": intent,
                },
                12,
            )
        except RpcTransportError as error:
            return {
                "dispatched": None,
                "reason": "PAGE_HANDOFF_DELIVERY_UNKNOWN",
                "transport_error": error.diagnostic,
            }

    def wait_for_change(self, step, snapshot, identity, seconds):
        """等待当前页面变化或期限到达；返回后仍须重新观察业务条件。"""
        from .page_events import wait_expression

        if time.monotonic() < getattr(self, "_page_event_retry_at", 0):
            return None
        connection = json.loads(self.state_file.read_text())
        expression = wait_expression(
            self.plan.get("wait_policy", {}),
            snapshot["url"],
            snapshot["page_revision"],
            round(seconds * 1000),
        )
        request = urllib.request.Request(
            "http://127.0.0.1:" + str(connection["port"]) + "/",
            data=self._encode_payload(
                {
                    "op": "eval",
                    "args": {
                        "match": snapshot["url"],
                        "expr": expression,
                    },
                }
            ),
            headers={
                self.header: connection["token"],
                "Content-Type": "application/json",
            },
        )
        # 页面侧只等 seconds，但生成繁忙时worker回包会明显变慢；预算必须留出余量，
        # 否则会把正常的“没等到变化”误判成传输失败。只重等同一页面，不重派发动作。
        budget = max(5, int(seconds) + 5)
        try:
            data = read_rpc_json(request, timeout=budget, operation="event_wait")
        except TimeoutError:
            self._page_event_retry_at = time.monotonic() + 5
            return None
        except RpcTransportError as error:
            if not _task_tab_busy(error):
                raise
            self._page_event_retry_at = time.monotonic() + 5
            return None
        if data.get("error") or not isinstance(data.get("result"), dict):
            raise worker_error("BROWSER_EVENT_WAIT_FAILED", data, request, operation="event_wait")
        return data["result"]

    def handle_interrupt(self, interrupt, identity, bindings, run_dir, remaining_ms):
        """将页面中断转交产品适配器，例如反问子流程。"""
        return self.project.adapter.handle_interrupt(
            self, interrupt, identity, bindings, run_dir, remaining_ms
        )

    def execute(self, step, target, snap, identity):
        """派发已核对的目标与输入，返回原始动作回执供 Engine 判断后续处理。"""
        if step.get("page_handoff") is not None or step.get("op") == "switch_page":
            from .page_handoff import validate_page_handoff

            validate_page_handoff(step, self.plan["environment"], self.plan.get("project_id"))
            if "page_handoff" not in getattr(self, "capabilities", set()):
                raise Blocked("PAGE_HANDOFF_WORKER_UPGRADE_REQUIRED")
            if (
                not isinstance(step.get("_handoff_intent_id"), str)
                or not step["_handoff_intent_id"]
            ):
                raise Blocked("PAGE_HANDOFF_PERSISTED_INTENT_REQUIRED")
        if (step.get("page_handoff") or {}).get("mode") == "new_child":
            source = _binding_key(snap.get("page_binding"))
            ids = {row["target_id"] for row in source["family"]} if source else set()
            if (
                not source
                or source["url"] != snap.get("url")
                or source["active_target_id"] not in ids
                or source["root_target_id"] not in ids
            ):
                raise Blocked("PAGE_HANDOFF_SOURCE_BINDING_REQUIRED")
        if step["op"] == "switch_page":
            return self._return_parent(step, target, snap, identity)
        if step["op"] == "upload":
            from .uploads import execute_upload

            return execute_upload(self, step, target, snap, identity)
        from .operation_ledger import click_uploads_file

        retained_upload_click = click_uploads_file(step)
        from .window_display import changes_window_display, require_window_permission

        window_change = changes_window_display(step)
        window_display_args = None
        if window_change:
            permission = require_window_permission(
                self.plan, getattr(self, "window_display_permission", None)
            )
            if permission.get("activate_pinned_target"):
                if (
                    not getattr(self, "execution_target_id", None)
                    or "native_display_activation" not in self.capabilities
                ):
                    raise Blocked("WINDOW_DISPLAY_WORKER_UPGRADE_REQUIRED")
                window_display_args = {
                    "kind": "fullscreen",
                    "activatePinnedTarget": self.execution_target_id,
                }
        recipe = getattr(self.project.adapter, "execute_recipe", None)
        if (
            recipe is not None
            and not step.get("page_handoff")
            and not step.get("download")
            and not retained_upload_click
            and not window_change
        ):
            receipt = recipe(self, step, target, snap, identity)
            if receipt is not None:
                return receipt
        if step["op"] in {"click", "hover", "drag", "fill", "key"}:
            if "native_act" not in getattr(self, "capabilities", set()):
                raise Blocked("NATIVE_WORKER_REQUIRED")
            if step.get("document_reload") and "native_document_reload" not in self.capabilities:
                raise Blocked("DOCUMENT_RELOAD_WORKER_UPGRADE_REQUIRED")
            if step["op"] == "drag" and (
                not isinstance(snap.get("drag_target"), str)
                or not snap["drag_target"]
                or snap["drag_target"] == target
            ):
                return {"dispatched": False, "reason": "drag_destination_not_bound"}
            native_started = time.monotonic()
            guard = self.request("guard", step, identity, target=target, token=snap["token"])
            if not guard.get("guarded"):
                return {
                    "dispatched": False,
                    "reason": guard.get("reason", "guard_failed"),
                }
            if retained_upload_click:
                from .uploads import verify_retained_upload_files

                try:
                    retained_files = verify_retained_upload_files(step)
                except Blocked as error:
                    return {"dispatched": False, "terminal": True, "reason": str(error)}
            native_budget = step.get("_native_timeout_ms")
            if native_budget is not None:
                native_budget -= int((time.monotonic() - native_started) * 1000)
                if native_budget <= 0:
                    return {"dispatched": False, "reason": "step_timeout", "terminal": True}
            if step.get("download") is not None:
                from .downloads import arm_download

                download_receipt = arm_download(self, step, snap)
                if download_receipt is not None:
                    return download_receipt
            connection = json.loads(self.state_file.read_text())
            req = urllib.request.Request(
                "http://127.0.0.1:" + str(connection["port"]) + "/",
                data=self._encode_payload(
                    {
                        "op": "native_act",
                        "args": {
                            "match": identity["url"] if identity else self.plan["environment"],
                            "target": target,
                            "observationToken": snap["token"],
                            "operation": step["op"],
                            **({"documentReload": {
                                **step["document_reload"],
                                "target_id": self.execution_target_id,
                            }} if step.get("document_reload") else {}),
                            **(
                                {"windowDisplay": window_display_args}
                                if window_display_args
                                else {}
                            ),
                            **({"dragTarget": snap["drag_target"]} if step["op"] == "drag" else {}),
                            **({"timeoutMs": native_budget} if native_budget is not None else {}),
                            **(
                                {
                                    "page_handoff": {
                                        **step["page_handoff"],
                                        "timeout_ms": step["page_handoff"].get("timeout_ms", 5000),
                                    },
                                    "handoff_intent_id": step["_handoff_intent_id"],
                                    "background_required": self.plan.get("browser_policy", {}).get(
                                        "background_new_tabs"
                                    )
                                    is True,
                                }
                                if step.get("page_handoff")
                                else {}
                            ),
                            **(
                                {
                                    "named_preview": {
                                        **step["named_preview"],
                                        "task_id": self._named_preview_scope(),
                                    }
                                }
                                if step.get("named_preview")
                                else {}
                            ),
                            "value": {
                                **self.plan["inputs"],
                                **step.get("input_overrides", {}),
                            }.get(step.get("input")),
                        },
                    }
                ),
                headers={
                    self.header: connection["token"],
                    "Content-Type": "application/json",
                },
            )
            try:
                result = read_rpc_json(req, timeout=12, operation="native_act." + step["op"])
            except RpcTransportError as error:
                return {
                    "dispatched": error.dispatched,
                    "error_type": "RPC_TRANSPORT_ERROR",
                    "reason": str(error),
                    "transport_error": error.diagnostic,
                }
            if result.get("error"):
                error = worker_error(
                    "NATIVE_WORKER_ERROR",
                    result,
                    req,
                    operation="native_act." + step["op"],
                )
                return {
                    "dispatched": error.dispatched,
                    "error_type": "NATIVE_WORKER_ERROR",
                    "reason": str(error),
                    "transport_error": error.diagnostic,
                }
            if step.get("download") is not None:
                from .downloads import record_download_receipt

                record_download_receipt(self, step, result)
            if retained_upload_click:
                result["retained_upload_files"] = retained_files
            if window_change:
                result["window_display_change"] = "fullscreen"
            sanitizer = getattr(self.project.adapter, "sanitize_native_receipt", None)
            return sanitizer(step, result) if sanitizer else result
        return self.request("execute", step, identity, target=target, token=snap["token"])


class WorkerPoolSession:
    """队列控制面：只复用已有工作进程，管理三个标签的持久租约。"""

    def __init__(self, session_file):
        self.session_file = Path(session_file)

    def _request(self, operation, args):
        connection = json.loads(self.session_file.read_text())
        request = urllib.request.Request(
            "http://127.0.0.1:" + str(connection["port"]) + "/",
            data=json.dumps({"op": operation, "args": args}).encode(),
            headers={"x-runner-token": connection["token"], "Content-Type": "application/json"},
        )
        result = read_rpc_json(request, timeout=15, operation=operation)
        if not isinstance(result, dict) or result.get("error"):
            raise worker_error("WORKER_POOL_ERROR", result, request, operation=operation)
        return result

    def configure_pool(self, pool_id, target_ids, environment=None):
        """显式登记现有标签；不新开或激活标签。"""
        return self._request(
            "configure_pool",
            {"pool_id": pool_id, "target_ids": target_ids, "environment": environment},
        )

    def pool_status(self):
        """读取空闲与被租用的槽位。"""
        return self._request("pool_status", {})

    def acquire_task(self, task_scope):
        """幂等取得指定标签，失败不自动换页。"""
        return self._request("acquire_task", task_scope)

    def release_task(self, task_scope, completed=False):
        """只有已持久化完成的任务才可归还标签。"""
        return self._request("release_task", {"task_scope": task_scope, "completed": completed})
