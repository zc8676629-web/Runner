"""将 Jev 浏览器接口映射到已有 Playwright 工作进程。

复用已连接会话，维护独立演示目标和后台渲染，避免抢用户当前标签页。"""

import base64
import hashlib
import json
import math
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .browser import Browser, StalePage


class BridgeError(RuntimeError):
    pass


class PlaywrightBridgeBrowser(Browser):
    """复用本机 Playwright 工作进程的浏览器接口，不建立第二条用户 Chrome 连接。"""

    def __init__(
        self,
        connection_file,
        *,
        target_id,
        allow_inputs=False,
        allow_background_tabs=False,
        keep_background_active=False,
        owned_target_id=None,
        transport=None,
    ):
        if type(allow_inputs) is not bool:
            raise ValueError("allow_inputs must be a boolean")
        if type(allow_background_tabs) is not bool:
            raise ValueError("allow_background_tabs must be a boolean")
        if type(keep_background_active) is not bool:
            raise ValueError("keep_background_active must be a boolean")
        if allow_background_tabs and not allow_inputs:
            raise ValueError("Background targets require explicit input authorization")
        if keep_background_active:
            if not allow_inputs or not allow_background_tabs:
                raise ValueError(
                    "Keeping a background target active requires explicit input "
                    "and background authorization"
                )
            if type(owned_target_id) is not str or not re.fullmatch(
                r"[A-Za-z0-9_-]{1,128}", owned_target_id
            ):
                raise ValueError("A valid owned target ID is required for background activity")
        config = json.loads(Path(connection_file).read_text(encoding="utf-8"))
        endpoint = config.get("endpoint", "")
        parts = urlsplit(endpoint)
        if (
            parts.scheme != "http"
            or parts.hostname not in {"127.0.0.1", "localhost"}
            or parts.username
            or parts.password
            or parts.query
            or parts.fragment
        ):
            raise ValueError("A local authenticated bridge endpoint is required")
        token = config.get("token")
        if not isinstance(token, str) or len(token) < 32:
            raise ValueError("Bridge authentication is missing")
        if not isinstance(target_id, str) or not target_id:
            raise ValueError("Select an existing bridge target")
        capability = config.get("background_targets", {})
        if allow_background_tabs and (
            not isinstance(capability, dict) or capability.get("enabled") is not True
        ):
            raise ValueError("This bridge has not authorized background targets")
        self.endpoint, self.allow_inputs = endpoint.rstrip("/"), allow_inputs
        self.allow_background_tabs = allow_background_tabs
        # Local authentication must never be forwarded through an environment
        # proxy when NO_PROXY is absent or the user's proxy settings change.
        self.client = httpx.Client(
            timeout=10,
            transport=transport,
            trust_env=False,
            headers={"Authorization": f"Bearer {token}"},
        )
        self.target = target_id
        self.session = target_id
        self.owns_target = False
        self.closed = False
        self.physical_target_id = None
        self.resource_identity = None
        self.keep_background_active = keep_background_active
        self.owned_target_id = None
        self.background_focus_active = False
        self.focus_restore_result = None
        self._focus_restore_needed = False
        self._close_lock = threading.Lock()
        try:
            targets = self._request("targets", {}, timeout=5)
            selected = next((item for item in targets if item.get("id") == target_id), None)
            if selected is None:
                raise ValueError("The selected existing page is unavailable")
            physical = selected.get("physical_target_id")
            if type(physical) is str and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", physical):
                self.physical_target_id = physical
                self.resource_identity = ("chrome-target", physical)
            if keep_background_active:
                prepared = self.prepare_background_target(owned_target_id)
                if (
                    prepared.get("status") != "ready"
                    or prepared.get("target_id") != self.target
                    or prepared.get("owned_target_id") != owned_target_id
                ):
                    raise BridgeError(
                        "Owned background preparation did not confirm this exact target; "
                        "no input was sent"
                    )
                if (
                    self.physical_target_id is not None
                    and self.physical_target_id != owned_target_id
                ):
                    raise BridgeError(
                        "Prepared owned target conflicts with the observed physical target"
                    )
                self.owned_target_id = self.physical_target_id = owned_target_id
                self.resource_identity = ("chrome-target", owned_target_id)
                self.owns_target = True
                # The command only simulates logical page focus. Never activate
                # Chrome or its OS window. Mark cleanup before a possibly partial
                # dispatch, so initialization failure still attempts restoration.
                self._focus_restore_needed = True
                focused = self.call("Emulation.setFocusEmulationEnabled", enabled=True)
                if type(focused) is not dict:
                    raise BridgeError("Logical background focus activation was not confirmed")
                self.background_focus_active = True
        except BaseException as error:
            try:
                self.close()
            except Exception:
                error.add_note(
                    "Background focus or HTTP cleanup was not confirmed; no foreground fallback was used"
                )
            raise

    def _request(self, operation, params, *, timeout=10):
        if self.closed:
            raise BridgeError("The bridge client is closed")
        return self._post_request(
            self.client, self.endpoint, self.target, operation, params, timeout=timeout
        )

    @staticmethod
    def _post_request(client, endpoint, target_id, operation, params, *, timeout):
        # httpx does not replay requests. A transport failure after input remains uncertain.
        try:
            response = client.post(
                endpoint + "/rpc",
                json={
                    "operation": operation,
                    "target_id": target_id,
                    "params": params,
                },
                timeout=timeout,
            )
        except httpx.HTTPError:
            raise BridgeError(
                "Browser transport failed; inspect the checkpoint before any input retry"
            ) from None
        if response.is_error:
            raise BridgeError(f"Browser bridge returned HTTP {response.status_code}")
        payload = response.json()
        if payload.get("ok") is not True:
            raise BridgeError(payload.get("error", "Browser bridge failed"))
        return payload.get("result")

    def call(self, method, **params):
        response_timeout = params.pop("_response_timeout", 10)
        if method.startswith("Input.") and not self.allow_inputs:
            raise BridgeError("Input is disabled for this read-only bridge client")
        if method in {
            "Target.activateTarget",
            "Page.bringToFront",
            "Page.navigate",
            "Target.createTarget",
        }:
            raise BridgeError(
                "Navigation, tab creation and foreground activation are not available here"
            )
        if method not in {
            "Runtime.evaluate",
            "Input.dispatchMouseEvent",
            "Input.dispatchKeyEvent",
            "Input.insertText",
            "Emulation.setFocusEmulationEnabled",
        }:
            raise BridgeError("Unsupported bridge protocol operation")
        return self._request("cdp", {"method": method, "params": params}, timeout=response_timeout)

    def _restore_background_focus(self):
        # Freeze the exact page and client for the one cleanup request. A late
        # worker cannot target a subsequently cleared or changed session alias.
        client, endpoint, target = self.client, self.endpoint, self.target
        done, outcome = threading.Event(), {}
        deadline = time.monotonic() + 0.9

        def restore():
            try:
                restored = self._post_request(
                    client,
                    endpoint,
                    target,
                    "cdp",
                    {
                        "method": "Emulation.setFocusEmulationEnabled",
                        "params": {"enabled": False},
                    },
                    timeout=0.75,
                )
                if type(restored) is not dict:
                    raise BridgeError("Logical background focus restoration was not confirmed")
                outcome["restored"] = True
            except Exception as error:
                outcome.update(restored=False, reason=type(error).__name__)
            finally:
                done.set()

        threading.Thread(target=restore, name="jev-background-focus-restore", daemon=True).start()
        if not done.wait(max(0, deadline - time.monotonic())):
            return {"restored": False, "reason": "deadline_expired"}
        return dict(outcome)

    def close(self):
        """释放本桥接器拥有的演示资源，保留共享工作进程。"""
        with self._close_lock:
            if self.closed:
                return
            self.closed = True
        failure = None
        try:
            if self._focus_restore_needed:
                self._focus_restore_needed = False
                self.focus_restore_result = self._restore_background_focus()
                self.background_focus_active = (
                    False if self.focus_restore_result["restored"] else None
                )
                if not self.focus_restore_result["restored"]:
                    failure = "Logical background focus restoration was not confirmed"
        except Exception:
            self.background_focus_active = None
            failure = "Logical background focus restoration was not confirmed"
        try:
            self.client.close()
        except Exception:
            failure = failure or "Local HTTP client cleanup was not confirmed"
        finally:
            # Browser-owned tab lifetime belongs to the caller. This cleanup
            # never calls Target.closeTarget, Page.bringToFront or activation.
            self.target = self.session = None
        if failure:
            raise BridgeError(failure)

    def act(self, action, page, text=None):
        """经现有工作进程执行一个受保护动作。"""
        if not self.allow_inputs and action.get("kind") != "wait":
            raise BridgeError("Mutation is disabled for this read-only bridge client")
        return super().act(action, page, text)

    def observe(self, screenshot=False):
        """读取绑定页面，并按请求补充可选截图。"""
        if screenshot is not False:
            raise BridgeError(
                "Use budgeted capture_evidence for pictures; observation does not take screenshots"
            )
        return super().observe(screenshot=False)

    def _background_operation(self, operation, params):
        if not self.allow_inputs or not self.allow_background_tabs:
            raise BridgeError(
                "Background targets require explicit authorization on client and server"
            )
        # There is no retry, newPage fallback, foreground action, or URL-based guess.
        result = self._request(operation, params)
        if not isinstance(result, dict) or result.get("status") not in {
            "ready",
            "preparation_required",
            "uncertain",
            "closed",
        }:
            raise BridgeError(
                "Background operation returned no confirmed state; inspect its trace before retrying"
            )
        ready_keys = ("target_id", "owned_target_id", "url")
        if result["status"] == "ready" and (
            operation == "close_owned_background"
            or any(not isinstance(result.get(key), str) or not result[key] for key in ready_keys)
        ):
            raise BridgeError("No independently associated background target was returned")
        if result["status"] == "closed" and operation != "close_owned_background":
            raise BridgeError("Background creation returned an invalid closed state")
        return result

    def allocate_background_target(self, url):
        if not isinstance(url, str) or not url or len(url) > 2048:
            raise ValueError("A bounded environment URL is required")
        return self._background_operation("allocate_background", {"url": url})

    def prepare_background_target(self, owned_target_id):
        """Read-only Target-ID association of a target already created by this bridge."""
        if (
            not isinstance(owned_target_id, str)
            or not owned_target_id
            or len(owned_target_id) > 128
        ):
            raise ValueError("An owned target ID is required")
        return self._background_operation(
            "prepare_background", {"owned_target_id": owned_target_id}
        )

    def close_owned_background_target(self, owned_target_id):
        if (
            not isinstance(owned_target_id, str)
            or not owned_target_id
            or len(owned_target_id) > 128
        ):
            raise ValueError("An owned target ID is required")
        return self._background_operation(
            "close_owned_background", {"owned_target_id": owned_target_id}
        )

    def page_identity(self):
        identity = self.evaluate(
            "({url:location.href,document_key:String(performance.timeOrigin),"
            "state_text:JSON.stringify(window.__jevFast?.pageKey?.() || null)})",
        )
        if not isinstance(identity, dict) or not identity.get("url"):
            raise StalePage("Page identity was not observable")
        identity["state_key"] = hashlib.sha256(identity.pop("state_text").encode()).hexdigest()
        return identity

    def capture_evidence(self, request, *, selector=None):
        """取得绑定现场的图片与身份元数据，供独立证据流程核对。"""
        from .evidence import CapturedImage, CaptureIdentity

        remaining = request.deadline - time.monotonic()
        if remaining <= 0 or request.cancel_event.is_set():
            raise TimeoutError("Evidence deadline expired")
        timeout_ms = max(1, math.floor(remaining * 1000))
        result = self._request(
            "screenshot",
            {
                "selector": selector,
                "timeout_ms": timeout_ms,
                "type": "png",
                "scale": "css",
            },
            timeout=max(0.001, remaining),
        )
        if request.cancel_event.is_set() or time.monotonic() > request.deadline:
            raise TimeoutError("Evidence capture returned after its deadline")
        return CapturedImage(
            data=base64.b64decode(result["data"], validate=True),
            format=result["format"],
            width=result["width"],
            height=result["height"],
            before=CaptureIdentity(**result["before"]),
            after=CaptureIdentity(**result["after"]),
        )
