"""Browser Harness 浏览器封装：读取当前页面、核对目标新鲜度并执行原生动作。"""

import hashlib
import json
import sys
import time
from pathlib import Path

from browser_harness.admin import ensure_daemon
from browser_harness.helpers import cdp

# Atomically read visible content and controls, preserving actual DOM node identity.
READ_STATE = Path(__file__).with_name("snapshot.js").read_text()
MARKER = f"(() => {{ const state={READ_STATE}; return state?.marker ?? null; }})()"


class StalePage(ValueError):
    """观察后页面已变化，当前目标不能继续执行。"""


class Browser:
    """封装浏览器协议调用与页面状态检查。"""

    def __init__(self, url=None, *, target_id=None):
        if (url is None) == (target_id is None):
            raise ValueError("Supply a URL or an existing target_id, not both")
        self.target = None
        self.session = None
        self.owns_target = target_id is None
        try:
            if self.owns_target:
                ensure_daemon()
                self.target = cdp("Target.createTarget", url="about:blank", background=True)[
                    "targetId"
                ]
            else:
                # Do not auto-launch Chrome or fall back to a fresh tab when attachment fails.
                tabs = cdp("Target.getTargets")["targetInfos"]
                if not any(t["targetId"] == target_id and t["type"] == "page" for t in tabs):
                    raise ValueError("The selected existing page is no longer available")
                self.target = target_id
            self.session = cdp("Target.attachToTarget", targetId=self.target, flatten=True)[
                "sessionId"
            ]
            if self.owns_target:
                self.call(
                    "Emulation.setDeviceMetricsOverride",
                    width=1120,
                    height=780,
                    deviceScaleFactor=1,
                    mobile=False,
                )
                # Owned background tabs keep rendering without activating the user's tab.
                self.call("Emulation.setFocusEmulationEnabled", enabled=True)
                self.call("Page.navigate", url=url)
            # Existing tabs retain their URL, viewport, focus, and current form state.
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if self.evaluate("document.readyState") == "complete":
                    break
                time.sleep(0.02)
        except BaseException:
            try:
                self.close()
            except Exception:
                pass
            raise

    def call(self, method, **params):
        return cdp(method, session_id=self.session, **params)

    def evaluate(self, expression):
        response = self.call("Runtime.evaluate", expression=expression, returnByValue=True)
        if response.get("exceptionDetails"):
            raise StalePage("Document changed during evaluation")
        return response.get("result", {}).get("value")

    def observe(self, screenshot=True):
        """一次读取当前可见控件和相关文字，生成新目标表。"""
        if getattr(self, "after_input", None):
            action, self.after_input = self.after_input, None
            # This is read-only and happens after execution was logged, even if navigation interrupts it.
            try:
                self.call(
                    "Runtime.evaluate",
                    expression="""(action => new Promise(resolve => {
                      const field=window.__jevFast?.nodes.get(action.node);
                      const autocomplete=action.kind==='fill' && field?.getAttribute('role')==='combobox';
                      let frames=0, stopped=false;
                      const finish=()=>{stopped=true;resolve()};
                      setTimeout(finish,autocomplete ? 200 : 50);
                      const ready=()=>{
                        if (stopped) return;
                        const ids=(field?.getAttribute('aria-controls')||field?.getAttribute('aria-owns')||'')
                          .split(/\\s+/).filter(Boolean);
                        const roots=ids.length ? ids.map(id=>document.getElementById(id)).filter(Boolean) : [document];
                        const options=roots.flatMap(root=>[...root.querySelectorAll('[role="option"]')]);
                        if (++frames>=2 && (!autocomplete || options.some(e=>{
                          const r=e.getBoundingClientRect();
                          return r.width && r.height && r.bottom>0 && r.top<innerHeight &&
                            e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true});
                        }))) finish();
                        else requestAnimationFrame(ready);
                      };
                      requestAnimationFrame(ready);
                    }))("""
                    + json.dumps(action)
                    + ")",
                    awaitPromise=True,
                    returnByValue=True,
                )
            except RuntimeError:
                pass
        for attempt in range(10):
            try:
                return self._operation(
                    {"operation": "observe", "session": self.session, "screenshot": screenshot}
                )
            except StalePage:
                if attempt == 9:
                    raise
                time.sleep(0.02)
        raise StalePage("Page did not settle")

    def fresh(self, page, action=None):
        """确认当前页面仍与目标观察一致。"""
        if action is not None and action["kind"] in {"click", "select", "fill"}:
            node = action["node"]
            if type(node) is not int:
                return False
            if page["guards"].get(str(node)) is None:
                return False
            current = self.evaluate(
                "(() => { const c=window.__jevFast; "
                f"return c ? [c.pageKey(),c.guard(c.nodes.get({node}))] : null; }})()"
            )
            return current == [page["page_key"], page["guards"].get(str(node))]
        return self.evaluate(MARKER) == page["marker"]

    def act(self, action, page, text=None):
        """在目标、页面及遮挡保护通过后执行一个动作。"""
        if not self.fresh(page, action):
            raise StalePage("Page changed since this decision. Observe again.")
        if action["kind"] == "wait":
            time.sleep(0.1)
        result = self._operation(
            {"operation": "act", "session": self.session, "action": action, "text": text}
        )
        self.after_input = action if action["kind"] != "wait" else None
        return result

    def _operation(self, request):
        return browser_operation(request, sender=self.call)

    def close(self):
        """关闭本对象拥有的资源，不关闭用户其他标签页。"""
        if self.target:
            if self.owns_target:
                cdp("Target.closeTarget", targetId=self.target)
            elif self.session:
                cdp("Target.detachFromTarget", sessionId=self.session)
            self.target = None
            self.session = None


def fingerprint(state):
    """生成可比较的页面状态摘要。"""
    content = {k: state[k] for k in ("url", "text", "actions", "scroll")}
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


def browser_operation(request, *, sender=None):
    """把受支持的动作映射成浏览器协议操作。"""
    operation = request["operation"]
    session = request["session"]

    def call(method, **params):
        if sender is not None:
            return sender(method, **params)
        return cdp(method, session_id=session, **params)

    def evaluate(expression):
        result = call("Runtime.evaluate", expression=expression, returnByValue=True)
        if result.get("exceptionDetails"):
            if operation == "act" and request["action"]["kind"] == "select":
                raise RuntimeError("Dropdown execution was interrupted; inspect before retrying.")
            raise StalePage("Document changed during evaluation")
        return result.get("result", {}).get("value")

    if operation == "act":
        action = request["action"]
        kind = action["kind"]
        if kind == "scroll":
            call(
                "Input.dispatchMouseEvent",
                type="mouseWheel",
                x=550,
                y=650,
                deltaX=0,
                deltaY=action["delta"],
            )
        elif kind != "wait":
            if type(action["node"]) is not int:
                raise ValueError("Invalid observed node")
            # Code-owned node IDs refer to actual observed elements, never model-generated selectors.
            target = evaluate(
                """(action => {
              const e=window.__jevFast?.nodes.get(action.node);
              if (!e?.isConnected || e.matches(':disabled') || e.closest('[aria-disabled="true"],[inert]') ||
                  !e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true})) return null;
              if (action.kind==='fill' && (e.readOnly || e.getAttribute('aria-readonly')==='true')) return null;
              const r=e.getBoundingClientRect(), x=r.x+r.width/2, y=r.y+r.height/2;
              if (!r.width || !r.height || x<0 || y<0 || x>=innerWidth || y>=innerHeight) return null;
              if (!e.contains(document.elementFromPoint(x,y))) return null;
              if (action.kind==='select') {
                if (e.tagName!=='SELECT' || ![...e.options].some(o=>o.value===action.value &&
                    !o.disabled && !o.closest('optgroup[disabled]'))) return null;
                e.value=action.value;
                e.dispatchEvent(new Event('input',{bubbles:true}));
                e.dispatchEvent(new Event('change',{bubbles:true}));
              }
              return {x,y};
            })("""
                + json.dumps(action)
                + ")"
            )
            if target is None:
                if kind == "select":
                    raise RuntimeError(
                        "Dropdown execution was not confirmed; inspect before retrying."
                    )
                raise StalePage("Target changed or is covered. Observe again.")
            if kind != "select":
                x, y = target["x"], target["y"]
                for event in ("mousePressed", "mouseReleased"):
                    call(
                        "Input.dispatchMouseEvent",
                        type=event,
                        x=x,
                        y=y,
                        button="left",
                        clickCount=1,
                    )
                if kind == "fill":
                    call(
                        "Input.dispatchKeyEvent",
                        type="keyDown",
                        key="a",
                        code="KeyA",
                        modifiers=4 if sys.platform == "darwin" else 2,
                        commands=["selectAll"],
                    )
                    call(
                        "Input.dispatchKeyEvent",
                        type="keyUp",
                        key="a",
                        code="KeyA",
                        modifiers=4 if sys.platform == "darwin" else 2,
                    )
                    call("Input.insertText", text=request["text"])
        return {"executed": action["id"]}

    info = evaluate(READ_STATE)
    if info is None:
        raise StalePage("Document is navigating")
    info["fingerprint"] = fingerprint(info)
    if request.get("screenshot", True):
        info["screenshot"] = call("Page.captureScreenshot", format="jpeg", quality=72)["data"]
    return info
