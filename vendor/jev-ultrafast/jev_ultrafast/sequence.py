"""执行明确步骤序列：观察、选择、捕获绑定值并按原进度恢复。"""

import json
import math
import re
import time
from copy import deepcopy
from datetime import date
from pathlib import Path

from .interaction import (
    CONTROL_SCROLL,
    PUBLIC_CONTROL_ROLES,
    click_calendar_title,
    ensure_control_visible,
    ensure_field_visible,
    reset_scroll_top,
)
from .calendar_navigation import navigate_calendar_title
from .readiness import validate_condition, wait_for_condition


class SequenceError(ValueError):
    """An explicit plan or its observed target cannot be safely executed."""


OPS = {
    "click",
    "fill",
    "select",
    "key",
    "calendar",
    "calendar_navigate",
    "bind_text",
    "reveal",
    "reset_scroll",
    "wait",
    "assert",
    "lock_url",
}
STEP_KEYS = {
    "id",
    "op",
    "target",
    "text",
    "value",
    "key",
    "title",
    "condition",
    "ready",
    "after",
    "skip_if",
    "timeout_ms",
    "capture",
}
TARGET_KEYS = {"scope", "name", "role", "match", "selector", "index", "saved"}
TARGETS = r"""(args => {
  const visible=e=>e?.isConnected && e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true});
  const roots=[...document.querySelectorAll(args.target.scope)].filter(visible);
  // A closing/opening popup animation can briefly expose zero or two roots.
  // This is a typed read-only pending state, never permission to choose a root.
  if (roots.length!==1) return {pending_scope:{count:roots.length}};
  const root=roots[0], cache=window.__jevFast;
  return {nodes:args.nodes.flatMap(id=>{
    const e=cache?.nodes.get(id);
    if (!visible(e) || !(root===e || root.contains(e)) ||
        (args.target.selector && !e.matches(args.target.selector)) ||
        e.matches(':disabled') || e.closest('[aria-disabled="true"],[inert]')) return [];
    if (args.editable && (e.readOnly || e.getAttribute('aria-readonly')==='true')) return [];
    const r=e.getBoundingClientRect(), x=r.x+r.width/2,y=r.y+r.height/2;
    if (!r.width || !r.height || x<0 || y<0 || x>=innerWidth || y>=innerHeight ||
        !e.contains(document.elementFromPoint(x,y))) return [];
    return [{node:id,x,y}];
  })};
})"""
CAPTURE = r"""(args => {
  const e=window.__jevFast?.nodes.get(args.node);
  if (!e?.isConnected) return {error:'Capture target is no longer connected'};
  const root=args.closest ? e.closest(args.closest) : e;
  if (!root) return {error:'Capture container was not found'};
  const matches=[...root.querySelectorAll(args.selector)];
  if (root.matches(args.selector)) matches.unshift(root);
  if (matches.length!==1) return {error:'Expected one capture text element'};
  const text=String(matches[0].textContent||'').trim();
  return text ? {text} : {error:'Captured text was empty'};
})"""
CSS_CHECK = r"""(selectors => {
  for (const selector of selectors) {
    try { document.querySelectorAll(selector); }
    catch { return {error:'Invalid CSS selector',selector}; }
  }
  return {ok:true};
})"""
REVEAL_TARGETS = r"""(target => {
  const roots=[...document.querySelectorAll(target.scope)].filter(e=>
    e.isConnected && e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}));
  if (roots.length!==1) return {error:'Expected one visible field scope'};
  const root=roots[0],cache=window.__jevFast;
  if (!cache || typeof cache.name!=='function') return {error:'Observe fields before revealing them'};
  const normalize=s=>String(s||'').replace(/\s+/g,'');
  const selector='input,textarea,[contenteditable="true"]';
  const fields=[...root.querySelectorAll(selector)];
  if(root.matches(selector))fields.unshift(root);
  const nodes=[];
  for (const e of fields) {
    if (!e.isConnected || ['password','file','hidden'].includes(e.type) || e.matches(':disabled') ||
        e.closest('[aria-disabled="true"],[aria-hidden="true"],[inert]') ||
        !e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}) ||
        (target.selector && !e.matches(target.selector))) continue;
    const label=cache.name(e),role=cache.role(e);
    if(target.role && role!==target.role)continue;
    if(target.name && (target.match==='contains' ? !normalize(label).includes(normalize(target.name)) :
        normalize(label)!==normalize(target.name)))continue;
    const entries=[...cache.nodes].filter(([,node])=>node===e);
    if(entries.length!==1)return {error:'Matching field has no unique observed node identity'};
    const r=e.getBoundingClientRect();
    if(!r.width || !r.height)continue;
    nodes.push({node:entries[0][0],label,role,x:r.x+r.width/2,y:r.y+r.height/2});
  }
  return {nodes};
})"""
BIND_TEXT = r"""(args => {
  const visible=e=>e?.isConnected && e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}) &&
    !e.closest('[aria-hidden="true"],[inert]');
  const privateField=e=>e.matches('input,textarea,[contenteditable="true"]') ||
    Boolean(e.closest('input,textarea,[contenteditable="true"]'));
  const roots=[...document.querySelectorAll(args.target.scope)].filter(visible);
  if(roots.length!==1)return {error:'Expected one visible binding scope'};
  const root=roots[0],cards=[...root.querySelectorAll(args.target.selector)];
  if(root.matches(args.target.selector))cards.unshift(root);
  const targets=[...new Set(cards)].filter(e=>visible(e)&&!privateField(e)).map(e=>{
    const r=e.getBoundingClientRect();return {e,x:r.x+r.width/2,y:r.y+r.height/2,width:r.width,height:r.height};
  }).filter(item=>item.width>0&&item.height>0&&Number.isFinite(item.x)&&Number.isFinite(item.y));
  targets.sort((a,b)=>a.y-b.y||a.x-b.x);
  const index=args.target.index===undefined ? 0 : args.target.index;
  if(args.target.index===undefined && targets.length!==1)
    return {error:'Binding target requires a unique element or explicit index'};
  if(index>=targets.length)return {error:'Binding index exceeds available visible targets'};
  const textOf=element=>{
    const matches=[...element.querySelectorAll(args.capture.selector)].filter(visible);
    if(element.matches(args.capture.selector)&&visible(element))matches.unshift(element);
    const selected=[...new Set(matches)];
    if(selected.length!==1||privateField(selected[0])||
       selected[0].querySelector('input,textarea,[contenteditable="true"]'))return null;
    const text=String(selected[0].textContent||'').trim();
    return text&&text.length<=8000 ? text : null;
  };
  const chosen=targets[index],text=textOf(chosen.e);
  if(text===null)return {error:'Expected one nonempty bounded public text element'};
  const normal=value=>String(value||'').replace(/\s+/g,'');
  if(targets.filter(item=>normal(textOf(item.e))===normal(text)).length!==1)
    return {error:'Bound text does not uniquely identify a current target'};
  return {text,index,x:chosen.x,y:chosen.y};
})"""


def _string(value, label):
    if not isinstance(value, str) or not value.strip():
        raise SequenceError(f"{label} must be a nonempty string")


def _refs(value, declared):
    if isinstance(value, dict):
        if "ref" in value:
            if (
                set(value) != {"ref"}
                or not isinstance(value["ref"], str)
                or value["ref"] not in declared
            ):
                raise SequenceError("References must name a preceding capture")
        else:
            for child in value.values():
                _refs(child, declared)
    elif isinstance(value, list):
        for child in value:
            _refs(child, declared)


def validate_steps(steps):
    """Validate an entire external plan without touching a browser or model."""
    if not isinstance(steps, list) or not steps:
        raise SequenceError("Supply a nonempty list of steps")
    seen, declared = set(), set()
    for step in steps:
        if not isinstance(step, dict) or set(step) - STEP_KEYS:
            raise SequenceError("A step contains unknown keys or is not an object")
        _string(step.get("id"), "Step id")
        if step["id"] in seen:
            raise SequenceError("Step ids must be unique")
        seen.add(step["id"])
        op = step.get("op")
        if op not in OPS:
            raise SequenceError("Unsupported step operation")
        timeout = step.get("timeout_ms", 120000)
        if type(timeout) is not int or not math.isfinite(timeout) or timeout < 0:
            raise SequenceError("timeout_ms must be a nonnegative integer")
        target = step.get("target")
        if op in {
            "click",
            "fill",
            "select",
            "key",
            "calendar",
            "calendar_navigate",
            "bind_text",
            "reveal",
            "reset_scroll",
        }:
            if not isinstance(target, dict) or set(target) - TARGET_KEYS:
                raise SequenceError("Supply a target with supported keys")
            _string(target.get("scope"), "Target scope")
            for key in ("name", "role", "selector", "saved"):
                if key in target:
                    _string(target[key], f"Target {key}")
            if target.get("match", "exact") not in {"exact", "contains"}:
                raise SequenceError("Target match must be exact or contains")
            if "index" in target and (type(target["index"]) is not int or target["index"] < 0):
                raise SequenceError("Target index must be a nonnegative integer")
            if "saved" in target and target["saved"] not in declared:
                raise SequenceError("Saved target must name a preceding capture")
            if op not in {"calendar", "calendar_navigate"} and not any(
                k in target for k in ("name", "selector", "saved")
            ):
                raise SequenceError("Target requires name, selector, or saved capture")
            if op == "calendar_navigate" and set(target) != {"scope"}:
                raise SequenceError("calendar_navigate takes only an explicit target scope")
            if op == "bind_text" and (
                set(target) - {"scope", "selector", "index"} or "selector" not in target
            ):
                raise SequenceError("bind_text requires scope, selector and optional index only")
            if op == "reset_scroll":
                if set(target) != {"scope", "selector"}:
                    raise SequenceError(
                        "reset_scroll requires only target scope and field selector"
                    )
            if op == "reveal" and target.get("role") in PUBLIC_CONTROL_ROLES and "index" in target:
                raise SequenceError("Public control reveal requires a unique target, not an index")
        elif target is not None:
            raise SequenceError("This operation does not take a target")
        required = {
            "fill": "text",
            "select": "value",
            "key": "key",
            "calendar": "title",
            "calendar_navigate": "title",
        }
        if op in required:
            key = required[op]
            if key == "text" and isinstance(step.get(key), dict):
                _refs(step[key], declared)
                if set(step[key]) != {"ref"}:
                    raise SequenceError("fill text must be an explicit string or capture reference")
            elif key not in step or not isinstance(step[key], str):
                raise SequenceError(f"{op} requires an explicit string {key}")
        for key in ("text", "value", "key", "title"):
            if key in step and required.get(op) != key:
                raise SequenceError(f"{key} is not valid for {op}")
        if op == "key" and step["key"] not in {"Enter", "Tab"}:
            raise SequenceError("Only explicit Enter or Tab keys are supported")
        if op in {"calendar", "calendar_navigate"}:
            title = step["title"]
            if not re.fullmatch(r"\d{4}-\d{2}(?:-\d{2})?", title):
                raise SequenceError("Calendar title must be full ISO YYYY-MM or YYYY-MM-DD")
            try:
                date.fromisoformat(title + "-01" if len(title) == 7 else title)
            except ValueError as error:
                raise SequenceError("Calendar title is not a valid ISO date") from error
        mutations = {
            "click",
            "fill",
            "select",
            "key",
            "calendar",
            "calendar_navigate",
            "reveal",
            "reset_scroll",
        }
        if op in mutations and "after" not in step:
            raise SequenceError("Every mutation requires an explicit after condition")
        if "skip_if" in step and op not in mutations:
            raise SequenceError("skip_if is only valid for mutations")
        if op in {"wait", "assert"}:
            if "condition" not in step:
                raise SequenceError(f"{op} requires a condition")
        elif "condition" in step:
            raise SequenceError("condition is only valid for wait or assert")
        prior = declared.copy()
        capture = step.get("capture")
        if op == "bind_text" and capture is None:
            raise SequenceError("bind_text requires an explicit text capture")
        if capture is not None:
            if op not in {"click", "fill", "select", "key", "bind_text"}:
                raise SequenceError("Capture requires an observed action target")
            if not isinstance(capture, dict) or set(capture) - {"as", "selector", "closest"}:
                raise SequenceError("Capture supports as, selector, and closest")
            _string(capture.get("as"), "Capture binding")
            _string(capture.get("selector"), "Capture selector")
            if "closest" in capture:
                _string(capture["closest"], "Capture closest")
            if op == "bind_text" and set(capture) != {"as", "selector"}:
                raise SequenceError("bind_text capture requires only as and selector")
            if capture["as"] in declared:
                raise SequenceError("Capture bindings must be unique")
            declared.add(capture["as"])
        for key in ("condition", "ready", "after", "skip_if"):
            if key in step:
                _refs(step[key], declared if key == "after" else prior)
                validate_condition(step[key])
    return deepcopy(steps)


def _normal(value):
    return "".join(str(value or "").split())


def _condition_ref(ref, phase):
    """Name the waited condition for logs: step id plus the wait it belongs to."""
    if ref is None:
        return phase
    return f"{ref}#{phase}"


def _resolve(value, bindings):
    if isinstance(value, dict):
        if set(value) == {"ref"}:
            if value["ref"] not in bindings:
                raise SequenceError("Capture reference has not been bound")
            return bindings[value["ref"]]
        return {k: _resolve(v, bindings) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve(v, bindings) for v in value]
    return value


def _selectors(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if key in {"scope", "selector", "closest"} and isinstance(child, str):
                yield child
            else:
                yield from _selectors(child)
    elif isinstance(value, list):
        for child in value:
            yield from _selectors(child)


class SequenceRunner:
    """Execute one validated plan once, without automatically replaying input."""

    def __init__(
        self,
        browser,
        steps,
        *,
        expected_url=None,
        journal=None,
        resolve_ambiguity=None,
        wait_interval_ms=100,
        action_guard=None,
    ):
        self.steps = validate_steps(steps)
        if expected_url is not None:
            _string(expected_url, "expected_url")
        if type(wait_interval_ms) is not int or not 1 <= wait_interval_ms <= 1000:
            raise SequenceError("wait_interval_ms must be an integer between 1 and 1000")
        if resolve_ambiguity is not None and not callable(resolve_ambiguity):
            raise SequenceError("resolve_ambiguity must be callable")
        if action_guard is not None and not callable(action_guard):
            raise SequenceError("action_guard must be callable")
        self.action_guard = action_guard
        self.browser, self.expected_url = browser, expected_url
        self.journal = Path(journal) if journal is not None else None
        if self.journal and not self.journal.parent.is_dir():
            raise SequenceError("Journal parent must already exist")
        if self.journal and (self.journal.exists() or self.journal.is_symlink()):
            raise SequenceError(
                "Journal already exists; preserve and inspect its execution evidence"
            )
        self._journal_owned = False
        self.resolve_ambiguity, self.wait_interval_ms = resolve_ambiguity, wait_interval_ms
        self.bindings, self.started = {}, False
        self.result = {"status": "ready", "steps": [], "bindings": self.bindings}

    def _save(self):
        if self.journal and self._journal_owned:
            temporary = self.journal.with_name(self.journal.name + ".tmp")
            temporary.write_text(
                json.dumps(self.result, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            temporary.replace(self.journal)

    def _claim_journal(self):
        if self.journal:
            # Exclusive creation closes the constructor-to-run race. Failed
            # claims never grant permission to replace another run's evidence.
            with self.journal.open("x", encoding="utf-8") as output:
                self._journal_owned = True
                output.write(json.dumps(self.result, ensure_ascii=False, indent=2))

    def _url(self):
        url = self.browser.evaluate("location.href")
        if not isinstance(url, str):
            raise SequenceError("Current URL was not observable")
        if self.expected_url is not None and url != self.expected_url:
            raise SequenceError("The browser is no longer on the locked URL")
        return url

    def _wait(self, condition, timeout_ms, *, phase="condition", ref=None):
        """Wait once and describe how the wait ended, not whether the case passed.

        The returned descriptor carries `wait_status`, the budget, the condition
        reference and the evaluation counts so the runner can persist them. A
        timeout raises with the same descriptor attached to the exception; it is
        never converted into a pass verdict.
        """
        started = time.perf_counter()
        try:
            outcome = wait_for_condition(
                self.browser,
                _resolve(condition, self.bindings),
                timeout_ms=timeout_ms,
                interval_ms=self.wait_interval_ms,
            )
        except TimeoutError as error:
            setattr(
                error,
                "wait_info",
                {
                    "phase": phase,
                    "condition_ref": _condition_ref(ref, phase),
                    "budget_ms": timeout_ms,
                    "interval_ms": self.wait_interval_ms,
                    "wait_status": getattr(error, "wait_status", "TIMEOUT"),
                    "wait_ms": getattr(
                        error, "wait_ms", round((time.perf_counter() - started) * 1000, 3)
                    ),
                    "checks": getattr(error, "checks", None),
                    "rpc_calls": getattr(error, "rpc_calls", None),
                    "checks_scope": getattr(error, "checks_scope", None),
                    "ready_on_first_check": None,
                },
            )
            raise
        if not isinstance(outcome, dict) or outcome.get("matched") is not True:
            raise SequenceError("Condition was not confirmed")
        waited = round((time.perf_counter() - started) * 1000, 3)
        info = {
            "phase": phase,
            "condition_ref": _condition_ref(ref, phase),
            "budget_ms": timeout_ms,
            "interval_ms": self.wait_interval_ms,
            "wait_status": outcome.get("wait_status", "READY"),
            "wait_ms": outcome.get("wait_ms", waited),
            "checks": outcome.get("checks"),
            "rpc_calls": outcome.get("rpc_calls"),
            "checks_scope": outcome.get("checks_scope"),
            "ready_on_first_check": outcome.get("ready_on_first_check"),
        }
        return outcome, waited, info

    def _target(self, step):
        target = deepcopy(step["target"])
        if "saved" in target:
            target["name"], target["match"] = self.bindings[target["saved"]], "contains"
            target.pop("index", None)
        return target

    def _candidates(self, step, target):
        page = self.browser.observe(screenshot=False)
        kind = "fill" if step["op"] == "key" else step["op"]
        actions = [a for a in page["actions"] if a["kind"] == kind and type(a.get("node")) is int]
        if kind == "select":
            actions = [a for a in actions if a.get("value") == step["value"]]
        if target.get("role"):
            actions = [a for a in actions if a.get("role") == target["role"]]
        if target.get("name"):
            wanted = _normal(target["name"])

            def matches(action):
                label = action["label"].split(" → ", 1)[0] if kind == "select" else action["label"]
                actual = _normal(label)
                return wanted in actual if target.get("match") == "contains" else actual == wanted

            actions = [a for a in actions if matches(a)]
        args = {
            "target": target,
            "nodes": sorted({a["node"] for a in actions}),
            "editable": kind == "fill",
        }
        current = self.browser.evaluate(TARGETS + "(" + json.dumps(args) + ")")
        if not isinstance(current, dict):
            raise SequenceError("Target scope was not observable")
        if current.get("error"):
            raise SequenceError(current["error"])
        if "pending_scope" in current:
            pending = current["pending_scope"]
            if (
                type(pending) is not dict
                or set(pending) != {"count"}
                or type(pending["count"]) is not int
                or pending["count"] < 0
                or pending["count"] == 1
            ):
                raise SequenceError("Target scope pending state was not observable")
            return page, [], pending
        geometries = {n["node"]: n for n in current.get("nodes", [])}
        actions = [a for a in actions if a["node"] in geometries]
        actions.sort(key=lambda a: (geometries[a["node"]]["y"], geometries[a["node"]]["x"]))
        return page, actions, None

    def _choose(self, step, target):
        deadline = time.monotonic() + step.get("timeout_ms", 120000) / 1000
        wait, observed = 0, time.time() * 1000
        waited_for_candidates, pending_count = False, None

        def scope_timeout():
            raise SequenceError(
                "Expected one visible target scope within the step timeout; "
                f"last pending scope count: {pending_count}"
            )

        while True:
            if pending_count is not None and time.monotonic() >= deadline:
                scope_timeout()
            page, actions, pending = self._candidates(step, target)
            observed = time.time() * 1000
            if pending_count is not None and time.monotonic() >= deadline:
                scope_timeout()
            if pending is not None:
                pending_count = pending["count"]
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    scope_timeout()
                started = time.perf_counter()
                time.sleep(min(0.1, remaining))
                wait += round((time.perf_counter() - started) * 1000, 3)
                continue
            insufficient = not actions or ("index" in target and target["index"] >= len(actions))
            if not insufficient or waited_for_candidates:
                break
            condition = {
                k: v for k, v in target.items() if k in {"scope", "name", "role", "selector"}
            }
            if target.get("match") == "contains":
                condition["match"] = "contains"
            condition.update(enabled=True, uncovered=True)
            if step["op"] in {"fill", "key"}:
                condition["editable"] = True
            if "index" in target:
                condition["min_count"] = target["index"] + 1
            _, waited, _info = self._wait(
                condition,
                max(0, int((deadline - time.monotonic()) * 1000)),
                phase="target",
                ref=step["id"],
            )
            wait += waited
            waited_for_candidates = True
        if not actions:
            raise SequenceError("No current observed target matched")
        if "index" in target:
            if target["index"] >= len(actions):
                raise SequenceError("Target index exceeds the current candidates")
            action = actions[target["index"]]
        elif len(actions) == 1:
            action = actions[0]
        elif self.resolve_ambiguity is not None:
            selected = self.resolve_ambiguity(
                step=deepcopy(step), page=page, candidates=deepcopy(actions)
            )
            matches = [a for a in actions if a["id"] == selected]
            if len(matches) != 1:
                raise SequenceError("Ambiguity resolver must return one offered candidate id")
            action = matches[0]
        else:
            raise SequenceError("Target is ambiguous; supply scope, index, or a resolver")
        return page, action, wait, observed

    def _capture(self, capture, action):
        args = {**capture, "node": action["node"]}
        captured = self.browser.evaluate(CAPTURE + "(" + json.dumps(args) + ")")
        if (
            not isinstance(captured, dict)
            or not isinstance(captured.get("text"), str)
            or not captured["text"].strip()
        ):
            error = captured.get("error") if isinstance(captured, dict) else None
            raise SequenceError(error or "Capture text was not observable")
        self.bindings[capture["as"]] = captured["text"]

    def _bind_text(self, step):
        args = {"target": step["target"], "capture": step["capture"]}
        captured = self.browser.evaluate(BIND_TEXT + "(" + json.dumps(args) + ")")
        if (
            type(captured) is not dict
            or captured.get("error")
            or type(captured.get("text")) is not str
            or not captured["text"].strip()
            or len(captured["text"]) > 8000
        ):
            error = captured.get("error") if type(captured) is dict else None
            raise SequenceError(error or "Explicit binding text was not uniquely observable")
        for previous in self.result["steps"]:
            target = previous.get("target", {})
            if (
                previous["op"] == "bind_text"
                and previous.get("captured_text")
                and previous.get("capture_selector") == step["capture"]["selector"]
                and all(target.get(key) == step["target"].get(key) for key in ("scope", "selector"))
                and target.get("index") != captured.get("index")
                and _normal(previous["captured_text"]) == _normal(captured["text"])
            ):
                raise SequenceError("Candidate order changed while freezing distinct target names")
        self.bindings[step["capture"]["as"]] = captured["text"]
        return captured

    def _reveal_target(self, step, target):
        page = self.browser.observe(screenshot=False)
        if target.get("role") in PUBLIC_CONTROL_ROLES:
            locator = {
                key: value
                for key, value in target.items()
                if key in {"scope", "selector", "name", "role", "match"}
            }
            observed = self.browser.evaluate(CONTROL_SCROLL + "(" + json.dumps(locator) + ")")
            if type(observed) is not dict or observed.get("error"):
                error = observed.get("error") if type(observed) is dict else None
                raise SequenceError(error or "Explicit public control could not be observed")
            if (
                type(observed.get("node")) is not int
                or observed["node"] < 1
                or type(observed.get("document_key")) is not list
                or len(observed["document_key"]) != 2
            ):
                raise SequenceError("Public control has no observed identity")
            locator.update(node=observed["node"], document_key=observed["document_key"])
            return {
                "id": f"control_{observed['node']}",
                "kind": "reveal",
                "label": observed.get("label"),
                "node": observed["node"],
                "control_locator": locator,
            }
        observed = self.browser.evaluate(REVEAL_TARGETS + "(" + json.dumps(target) + ")")
        if not isinstance(observed, dict) or observed.get("error"):
            error = observed.get("error") if isinstance(observed, dict) else None
            raise SequenceError(error or "Explicit field could not be observed")
        fields = sorted(observed.get("nodes", []), key=lambda field: (field["y"], field["x"]))
        fields = [{"id": f"field_{field['node']}", "kind": "reveal", **field} for field in fields]
        if "index" in target:
            if target["index"] >= len(fields):
                raise SequenceError("Reveal index exceeds the available fields")
            field = fields[target["index"]]
        elif len(fields) == 1:
            field = fields[0]
        elif len(fields) > 1 and self.resolve_ambiguity is not None:
            selected = self.resolve_ambiguity(
                step=deepcopy(step), page=page, candidates=deepcopy(fields)
            )
            matches = [field for field in fields if field["id"] == selected]
            if len(matches) != 1:
                raise SequenceError("Ambiguity resolver must return one offered field id")
            field = matches[0]
        else:
            raise SequenceError("Reveal requires one matching field or an explicit index")
        return field

    def run(self):
        if self.started:
            raise SequenceError(
                "A sequence may only run once; inspect its journal before another plan"
            )
        self.started = True
        self.result["status"] = "running"
        started = time.perf_counter()
        active_record = None
        action_attempted = False
        try:
            self._claim_journal()
            css = list(dict.fromkeys(_selectors(self.steps)))
            check = self.browser.evaluate(CSS_CHECK + "(" + json.dumps(css) + ")")
            if not isinstance(check, dict) or check.get("ok") is not True:
                raise SequenceError("Plan contains invalid CSS selectors")
            self._url()
            for step in self.steps:
                self._url()
                record = {
                    "id": step["id"],
                    "op": step["op"],
                    "status": "pending",
                    "wait_ms": 0,
                    "after_wait_ms": 0,
                    "execution_ms": 0,
                    "input_dispatched": False,
                }
                action_attempted = False
                active_record = record
                self.result["steps"].append(record)
                self._save()
                timeout = step.get("timeout_ms", 120000)
                if "ready" in step:
                    outcome, waited, wait_info = self._wait(
                        step["ready"], timeout, phase="ready", ref=step["id"]
                    )
                    record.update(
                        wait_ms=waited,
                        ready_wait=wait_info,
                        ready_observed_at=outcome.get("observed_at_ms"),
                    )
                if "skip_if" in step:
                    try:
                        _, _, _ = self._wait(step["skip_if"], 0, phase="skip_if", ref=step["id"])
                    except TimeoutError:
                        pass
                    else:
                        if step.get("capture"):
                            _, action, waited, observed = self._choose(step, self._target(step))
                            self._capture(step["capture"], action)
                            record.update(
                                wait_ms=record["wait_ms"] + waited, ready_observed_at=observed
                            )
                        _, skipped_after, after_info = self._wait(
                            step["after"], timeout, phase="after", ref=step["id"]
                        )
                        record.update(after_wait_ms=skipped_after, after_wait=after_info)
                        self._url()
                        record.update(skipped=True, status="verified")
                        self._save()
                        active_record = None
                        continue
                if step["op"] in {"wait", "assert"}:
                    outcome, waited, wait_info = self._wait(
                        step["condition"],
                        0 if step["op"] == "assert" else timeout,
                        phase="condition",
                        ref=step["id"],
                    )
                    record.update(
                        wait_ms=record["wait_ms"] + waited,
                        condition_wait=wait_info,
                        ready_observed_at=outcome.get("observed_at_ms"),
                        status="verified",
                    )
                elif step["op"] == "lock_url":
                    self.expected_url = self._url()
                    self.result["locked_url"] = self.expected_url
                    record["status"] = "verified"
                elif step["op"] == "bind_text":
                    self._url()
                    bound = self._bind_text(step)
                    self._url()
                    record.update(
                        status="verified",
                        captured_text=bound["text"],
                        binding=step["capture"]["as"],
                        capture_selector=step["capture"]["selector"],
                        target={
                            **deepcopy(step["target"]),
                            "index": bound.get("index"),
                            "x": bound.get("x"),
                            "y": bound.get("y"),
                        },
                    )
                else:
                    action_attempted = True
                    page, action = None, None
                    if step["op"] == "reveal":
                        action = self._reveal_target(step, self._target(step))
                        record["ready_observed_at"] = time.time() * 1000
                        record["target"] = {
                            "id": action["id"],
                            "label": action["label"],
                            "node": action["node"],
                        }
                    elif step["op"] == "reset_scroll":
                        record["target"] = deepcopy(step["target"])
                        record.setdefault("ready_observed_at", time.time() * 1000)
                    elif step["op"] not in {"calendar", "calendar_navigate"}:
                        page, action, waited, observed = self._choose(step, self._target(step))
                        record["wait_ms"] += waited
                        if waited or record.get("ready_observed_at") is None:
                            record["ready_observed_at"] = observed
                        record["target"] = {
                            "id": action["id"],
                            "label": action["label"],
                            "node": action["node"],
                        }
                        if step.get("capture"):
                            self._capture(step["capture"], action)
                    if self.action_guard is not None:
                        self.action_guard(step=deepcopy(step), action=deepcopy(action))
                    record["status"] = "armed"
                    self._save()
                    self._url()
                    record["action_started_at"] = time.time() * 1000
                    if record.get("ready_observed_at") is not None:
                        record["ready_to_dispatch_ms"] = max(
                            0,
                            record["action_started_at"] - record["ready_observed_at"],
                        )
                    input_started = time.perf_counter()
                    try:
                        if step["op"] == "calendar":
                            receipt = click_calendar_title(
                                self.browser, step["title"], scope=step["target"]["scope"]
                            )
                        elif step["op"] == "calendar_navigate":

                            def persist_calendar(event):
                                events = record.setdefault("calendar_log", [])
                                prior = next(
                                    (
                                        index
                                        for index, item in enumerate(events)
                                        if item["id"] == event["id"]
                                    ),
                                    None,
                                )
                                if prior is None:
                                    events.append(deepcopy(event))
                                else:
                                    events[prior] = deepcopy(event)
                                if event["status"] in {"armed", "dispatched", "uncertain"}:
                                    record["status"] = event["status"]
                                self._save()

                            receipt = navigate_calendar_title(
                                self.browser,
                                step["title"],
                                scope=step["target"]["scope"],
                                on_event=persist_calendar,
                                timeout_ms=max(1, min(20000, timeout)),
                                interval_ms=self.wait_interval_ms,
                            )
                        elif step["op"] == "reveal":
                            if "control_locator" in action:

                                def persist_scroll(event):
                                    events = record.setdefault("scroll_log", [])
                                    prior = next(
                                        (
                                            index
                                            for index, item in enumerate(events)
                                            if item["id"] == event["id"]
                                        ),
                                        None,
                                    )
                                    if prior is None:
                                        events.append(deepcopy(event))
                                    else:
                                        events[prior] = deepcopy(event)
                                    if event["status"] in {"armed", "dispatched", "uncertain"}:
                                        record["status"] = event["status"]
                                    self._save()

                                receipt = ensure_control_visible(
                                    self.browser,
                                    **action["control_locator"],
                                    on_event=persist_scroll,
                                )
                            else:
                                receipt = ensure_field_visible(
                                    self.browser, scope=step["target"]["scope"], node=action["node"]
                                )
                        elif step["op"] == "reset_scroll":
                            receipt = reset_scroll_top(
                                self.browser,
                                scope=step["target"]["scope"],
                                field_selector=step["target"]["selector"],
                            )
                        elif step["op"] == "key":
                            self.browser.act({**action, "kind": "click"}, page)
                            focused = self.browser.evaluate(
                                "(() => { const e=window.__jevFast?.nodes.get("
                                + str(action["node"])
                                + "); "
                                "return Boolean(e && document.activeElement===e && "
                                '(["INPUT","TEXTAREA"].includes(e.tagName) || e.isContentEditable===true)); })()',
                            )
                            if focused is not True:
                                raise SequenceError(
                                    "Explicit key target lost focus; no key was dispatched"
                                )
                            key_code = {"Enter": 13, "Tab": 9}[step["key"]]
                            for event in ("keyDown", "keyUp"):
                                self.browser.call(
                                    "Input.dispatchKeyEvent",
                                    type=event,
                                    key=step["key"],
                                    code=step["key"],
                                    windowsVirtualKeyCode=key_code,
                                    nativeVirtualKeyCode=key_code,
                                )
                            receipt = {"key": step["key"]}
                        else:
                            receipt = self.browser.act(
                                action, page, text=_resolve(step.get("text"), self.bindings)
                            )
                    except BaseException:
                        record["status"] = "uncertain"
                        record["execution_ms"] = round(
                            (time.perf_counter() - input_started) * 1000, 3
                        )
                        self._save()
                        raise
                    record.update(
                        status="dispatched",
                        receipt=receipt,
                        input_dispatched=True,
                        execution_ms=round((time.perf_counter() - input_started) * 1000, 3),
                    )
                    self._save()
                    try:
                        if "after" in step:
                            _, dispatched_after, after_info = self._wait(
                                step["after"], timeout, phase="after", ref=step["id"]
                            )
                            record.update(after_wait_ms=dispatched_after, after_wait=after_info)
                        else:
                            self.browser.observe(screenshot=False)
                        self._url()
                    except BaseException:
                        record["status"] = "uncertain"
                        if step["op"] == "calendar_navigate" and record.get("calendar_log"):
                            record["calendar_log"][-1].update(
                                status="uncertain", reason="Step outcome not confirmed"
                            )
                        self._save()
                        raise
                    record["status"] = "verified"
                    if step["op"] == "calendar_navigate" and record.get("calendar_log"):
                        record["calendar_log"][-1].update(
                            status="verified", verified_by="step_after"
                        )
                if "after" in step and step["op"] in {"wait", "assert", "lock_url", "bind_text"}:
                    _, plain_after, after_info = self._wait(
                        step["after"], timeout, phase="after", ref=step["id"]
                    )
                    record.update(after_wait_ms=plain_after, after_wait=after_info)
                self._save()
                active_record = None
            self.result["status"] = "complete"
        except BaseException as error:
            uncertain = active_record is not None and active_record["status"] == "uncertain"
            # `dispatched` describes the real input state of this step, never the
            # wait phase: a skip_if branch or a read-only step can time out in
            # `after` without ever sending input. Only a genuinely dispatched
            # mutation stays uncertain, and nothing is replayed either way.
            dispatched = bool(active_record and active_record.get("input_dispatched")) or (
                action_attempted and uncertain
            )
            if active_record is not None and not uncertain:
                active_record["status"] = "failed"
            self.result["status"] = "stopped"
            self.result["error"] = {"type": type(error).__name__, "message": str(error)}
            wait_info = getattr(error, "wait_info", None)
            if isinstance(wait_info, dict):
                # The wait descriptor is persisted with the failure so a timeout
                # can be told apart from a rejected step while the phase (`ready`
                # or `after`) stays available for locating the wait.
                self.result["error"]["wait"] = wait_info
                self.result["error"]["dispatched"] = dispatched
                self.result["error"]["uncertain"] = uncertain or (
                    dispatched and wait_info["phase"] == "after"
                )
            self._save()
            raise
        finally:
            self.result["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 3)
            self._save()
        return deepcopy(self.result)
