"""按明确就绪条件进行有界等待，区分页面未准备好和导航失效。"""

import json
import time

from jev_ultrafast.browser import StalePage
from jev_ultrafast.interaction import PUBLIC_CONTROL_ROLES

_LEAF_KEYS = {
    "scope",
    "selector",
    "name",
    "role",
    "text",
    "value",
    "checked",
    "match",
    "count",
    "min_count",
    "enabled",
    "uncovered",
    "editable",
    "visible",
    "url",
    "url_prefix",
    "nonempty_value",
    "in_viewport",
    "url_not",
}
_TEXT_KEYS = {"name", "role", "text", "value", "url", "url_not", "url_prefix", "scope", "selector"}
_BOOL_KEYS = {
    "checked",
    "enabled",
    "uncovered",
    "editable",
    "visible",
    "nonempty_value",
    "in_viewport",
}
_BINDABLE = {"name", "text", "value"}


def validate_condition(condition, *, allow_refs=True):
    """检查等待条件的结构和允许范围。"""

    def visit(item, depth):
        if depth > 8 or type(item) is not dict or not item:
            raise ValueError(
                "A readiness condition must be a nonempty object, at most eight levels deep"
            )
        keys = set(item)
        if any(type(key) is not str for key in keys):
            raise ValueError("Readiness condition keys must be strings")
        if "all" in keys or "any" in keys:
            if len(keys) != 1:
                raise ValueError("all/any cannot be combined with other condition keys")
            children = item[next(iter(keys))]
            if type(children) is not list or not 1 <= len(children) <= 50:
                raise ValueError("all/any requires between one and fifty conditions")
            for child in children:
                visit(child, depth + 1)
            return
        if keys - _LEAF_KEYS:
            raise ValueError(
                "Unknown readiness condition keys: " + ", ".join(sorted(keys - _LEAF_KEYS))
            )
        url_only = keys <= {"url", "url_not", "url_prefix"}
        if not url_only and "scope" not in item:
            raise ValueError("DOM conditions require an explicit scope")
        for key in keys & _TEXT_KEYS:
            value = item[key]
            if allow_refs and key in _BINDABLE and type(value) is dict and set(value) == {"ref"}:
                if type(value["ref"]) is str and value["ref"].strip():
                    continue
            if (
                type(value) is not str
                or (key != "value" and not value.strip())
                or len(value) > 8000
            ):
                raise ValueError(f"{key} must be a string; unresolved refs are not executable")
        for key in keys & _BOOL_KEYS:
            if type(item[key]) is not bool:
                raise ValueError(f"{key} must be a boolean")
        if "match" in item and (
            type(item["match"]) is not str or item["match"] not in {"exact", "contains"}
        ):
            raise ValueError("match must be exact or contains")
        if "count" in item and "min_count" in item:
            raise ValueError("Use count or min_count, not both")
        for key in keys & {"count", "min_count"}:
            if type(item[key]) is not int or not 0 <= item[key] <= 10000:
                raise ValueError(f"{key} must be a nonnegative integer")
        if item.get("visible") is False and keys & {"count", "min_count"}:
            raise ValueError("visible=False is an absence condition and does not accept a count")
        if item.get("in_viewport") is False:
            if not keys & {"selector", "name"}:
                raise ValueError(
                    "Off-viewport readiness requires an explicit control selector or name"
                )
            if item.get("visible") is False or keys & {"value", "nonempty_value", "editable"}:
                raise ValueError(
                    "Off-viewport readiness only reads displayed public controls, never field values"
                )
            if item.get("uncovered") is True:
                raise ValueError(
                    "Off-viewport readiness cannot require an uncovered center; reveal the control first"
                )
            if (
                "role" in item
                and item["role"] not in PUBLIC_CONTROL_ROLES
                or any(item.get(key, 1) != 1 for key in ("count", "min_count"))
            ):
                raise ValueError("Off-viewport readiness requires one public control")

    visit(condition, 0)
    return condition


# All condition values enter via JSON. This code has no input, navigation, DOM
# writes, business callbacks, credentials, or page-content return paths.
WAIT_EXPRESSION = r"""(args => new Promise(resolve => {
  const {condition,timeout_ms,interval_ms}=args;
  let observer=null, timer=null, deadlineTimer=null, stopped=false, evals=0;
  const cleanup=()=>{
    stopped=true; observer?.disconnect();
    if (timer!==null) clearInterval(timer);
    if (deadlineTimer!==null) clearTimeout(deadlineTimer);
  };
  const finish=result=>{if (!stopped) {cleanup();resolve(result);}};
  const normalize=value=>String(value??'').replace(/\s+/g,' ').trim();
  const compare=(actual,expected,mode,name=false)=>{
    const a=name ? String(actual??'').replace(/\s+/g,'') : normalize(actual),
      b=name ? String(expected??'').replace(/\s+/g,'') : normalize(expected);
    return mode==='contains' ? a.includes(b) : a===b;
  };
  const enabled=e=>!e.matches(':disabled') && !e.closest('[aria-disabled="true"],[inert]');
  const editable=e=>enabled(e) && !e.readOnly && e.getAttribute('aria-readonly')!=='true' &&
    ((['INPUT','TEXTAREA'].includes(e.tagName) &&
      !['password','file','hidden','button','submit','reset','checkbox','radio'].includes(e.type)) ||
      e.isContentEditable===true);
  const displayed=e=>{
    if (!e.isConnected || e.closest('[aria-hidden="true"],[inert]') ||
        !e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true})) return false;
    const r=e.getBoundingClientRect();
    return r.width>0 && r.height>0;
  };
  const publicControl=e=>{
    if (e.tagName==='INPUT')return ['button','submit','reset','image','checkbox','radio'].includes(e.type);
    if (['TEXTAREA','SELECT'].includes(e.tagName) || e.isContentEditable===true)return false;
    if (['BUTTON','SUMMARY'].includes(e.tagName) || e.tagName==='A' && e.getAttribute('href')!==null)return true;
    return ['button','link','checkbox','radio','switch','tab','menuitem','menuitemradio','option']
      .includes(window.__jevFast?.role?.(e));
  };
  const visible=e=>{
    if (!displayed(e))return false;
    const r=e.getBoundingClientRect();
    let left=Math.max(0,r.left),right=Math.min(innerWidth,r.right),
      top=Math.max(0,r.top),bottom=Math.min(innerHeight,r.bottom);
    for(let p=e.parentElement;p;p=p.parentElement) {
      const style=getComputedStyle(p),box=p.getBoundingClientRect();
      if (/auto|scroll|hidden|clip/.test(style.overflowX)) {
        left=Math.max(left,box.left);right=Math.min(right,box.right);
      }
      if (/auto|scroll|hidden|clip/.test(style.overflowY)) {
        top=Math.max(top,box.top);bottom=Math.min(bottom,box.bottom);
      }
    }
    return right>left && bottom>top;
  };
  const uncovered=e=>{
    const r=e.getBoundingClientRect(),x=r.left+r.width/2,y=r.top+r.height/2;
    return x>=0 && y>=0 && x<innerWidth && y<innerHeight && e.contains(document.elementFromPoint(x,y));
  };
  const scopes=new Set(), parents=new Set();
  const matches=cond=>{
    if (cond.all || cond.any) {
      const children=(cond.all||cond.any).map(matches);
      return {matched:cond.all ? children.every(c=>c.matched) : children.some(c=>c.matched),
        count:children.reduce((sum,c)=>sum+(c.matched ? c.count : 0),0)};
    }
    if ((cond.url!==undefined && location.href!==cond.url) ||
        (cond.url_not!==undefined && location.href===cond.url_not) ||
        (cond.url_prefix!==undefined && !location.href.startsWith(cond.url_prefix)))
      return {matched:false,count:0};
    if (cond.scope===undefined) return {matched:true,count:1};
    let roots=[...document.querySelectorAll(cond.scope)];
    if (cond.in_viewport===false) {
      roots=roots.filter(displayed);
      if(roots.length>1)throw Error('Off-viewport readiness requires one displayed scope');
      if(!roots.length)return {matched:false,count:0};
    }
    for (const root of roots) {scopes.add(root);if(root.parentElement)parents.add(root.parentElement);}
    const candidates=new Set();
    for (const root of roots) {
      if (cond.selector===undefined || root.matches(cond.selector)) candidates.add(root);
      for (const e of root.querySelectorAll(cond.selector||'*')) candidates.add(e);
    }
    let count=0;
    for (const e of candidates) {
      // Absence means no visible matching target, never a hidden alternate.
      if (cond.in_viewport===false ? !displayed(e) || !publicControl(e) : !visible(e)) continue;
      if (cond.name!==undefined && !compare(window.__jevFast.name(e),cond.name,cond.match||'exact',true)) continue;
      if (cond.role!==undefined && window.__jevFast.role(e)!==cond.role) continue;
      if (cond.text!==undefined && !compare(e.innerText,cond.text,cond.match||'contains')) continue;
      if (cond.enabled!==undefined && enabled(e)!==cond.enabled) continue;
      if (cond.editable!==undefined && editable(e)!==cond.editable) continue;
      if (cond.uncovered!==undefined && uncovered(e)!==cond.uncovered) continue;
      if (cond.checked!==undefined) {
        const checked=e.tagName==='INPUT' && ['checkbox','radio'].includes(e.type) ?
          e.checked : e.getAttribute('aria-checked')==='true';
        if (checked!==cond.checked) continue;
      }
      if (cond.value!==undefined || cond.nonempty_value!==undefined) {
        if (['password','file','hidden'].includes(e.type))
          throw Error('Value conditions cannot read password, file, or hidden fields');
        if (!['INPUT','TEXTAREA','SELECT'].includes(e.tagName)) continue;
        const value=String(e.value);
        if (cond.value!==undefined && value!==cond.value) continue;
        if (cond.nonempty_value!==undefined && Boolean(value.trim())!==cond.nonempty_value) continue;
      }
      count++;
    }
    if(cond.in_viewport===false && count>1)throw Error('Off-viewport readiness target is ambiguous');
    return {matched:cond.visible===false ? count===0 :
      cond.count!==undefined ? count===cond.count : count>=(cond.min_count??1),count};
  };
  const needsCache=cond=>cond.all || cond.any ? (cond.all||cond.any).some(needsCache) :
    cond.name!==undefined || cond.role!==undefined || cond.in_viewport===false;
  if (needsCache(condition) && (typeof window.__jevFast?.name!=='function' ||
      typeof window.__jevFast?.role!=='function')) {finish({needs_cache:true,evals:0});return;}
  let watched=[];
  const check=()=>{
    if(stopped)return;
    evals+=1;
    try {
      scopes.clear();parents.clear();
      const result=matches(condition);
      if(result.matched){finish({...result,observed_at_ms:Date.now(),evals});return;}
      const next=[...scopes,...parents];
      const fallback=!next.length && document.documentElement;
      if(fallback)next.push(document.documentElement);
      if(next.length!==watched.length || next.some((e,i)=>e!==watched[i])) {
        observer.disconnect();
        for(const root of next)observer.observe(root,scopes.has(root) || root===fallback ?
          {subtree:true,childList:true,attributes:true,characterData:true} : {childList:true});
        watched=next;
      }
    }catch(error){finish({error:String(error.message||error),evals});}
  };
  observer=new MutationObserver(check);
  timer=setInterval(check,interval_ms);
  deadlineTimer=setTimeout(()=>finish({matched:false,observed_at_ms:Date.now(),evals}),timeout_ms);
  check();
}))"""


def _navigation_error(error):
    message = str(error).lower()
    return any(
        text in message
        for text in (
            "execution context was destroyed",
            "cannot find context",
            "document changed",
            "document is navigating",
        )
    )


def wait_for_condition(browser, condition, *, timeout_ms=120000, interval_ms=100):
    """按当前条件反复观察直到就绪或超时，等待过程不调用模型。"""
    validate_condition(condition, allow_refs=False)
    for key, value in [("timeout_ms", timeout_ms), ("interval_ms", interval_ms)]:
        if type(value) is not int or value < (0 if key == "timeout_ms" else 1):
            raise ValueError(f"{key} must be a valid nonnegative timeout or positive interval")
    if interval_ms > 1000:
        raise ValueError("interval_ms must not exceed 1000")
    start = time.monotonic()
    deadline = start + timeout_ms / 1000
    context_resets = 0
    navigation_resets = 0
    cache_inits = 0
    restart_chunk = True
    rpc_calls = 0
    page_evals = 0
    evals_known = True
    while restart_chunk or time.monotonic() < deadline:
        restart_chunk = False
        rpc_calls += 1
        remaining = max(0, int((deadline - time.monotonic()) * 1000))
        args = {
            "condition": condition,
            "timeout_ms": min(20000, remaining),
            "interval_ms": interval_ms,
        }
        try:
            response = browser.call(
                "Runtime.evaluate",
                expression=WAIT_EXPRESSION + "(" + json.dumps(args) + ")",
                awaitPromise=True,
                returnByValue=True,
                _response_timeout=args["timeout_ms"] / 1000 + 5,
            )
            if response.get("exceptionDetails"):
                details = response["exceptionDetails"]
                message = details.get("exception", {}).get("description") or details.get("text", "")
                if _navigation_error(message):
                    raise StalePage(message)
                raise ValueError("Readiness evaluation failed: " + message)
            result = response.get("result", {}).get("value")
            if not isinstance(result, dict):
                raise RuntimeError("Readiness evaluation did not return a condition result")
            if result.get("error"):
                raise ValueError("Readiness condition failed: " + result["error"])
            chunk_evals = result.pop("evals", None)
            if type(chunk_evals) is int and chunk_evals >= 0:
                page_evals += chunk_evals
                result["evals_last_chunk"] = chunk_evals
            else:
                # A page that does not report its own counter leaves the count
                # unknown; it is never inferred from transport round trips.
                evals_known = False
            if result.get("needs_cache"):
                browser.observe(screenshot=False)
                # Cache initialization is not a condition evaluation and does not
                # restart the page, so it adds no count and is not treated as a
                # navigation reset. Only the retry itself is counted.
                cache_inits += 1
                restart_chunk = True
            elif result.get("matched"):
                wait_ms = round((time.monotonic() - start) * 1000)
                # wait_status records how the wait ended; it is not a business verdict.
                # `checks` is the number of real in-page condition evaluations
                # (counted inside the injected script), so an already-satisfied
                # condition returns immediately with one evaluation (0 ms is legal),
                # while a later match shows two or more. `rpc_calls` keeps the
                # transport count under its own name; chunk restarts make the
                # cumulative count partial, so first-check attribution is withheld.
                if not evals_known:
                    scope, first_ready = "unknown", None
                elif navigation_resets:
                    scope, first_ready = "partial_after_reset", False
                else:
                    scope, first_ready = "complete", page_evals == 1
                return {
                    **result,
                    "wait_ms": wait_ms,
                    "wait_status": "READY",
                    "checks": page_evals if evals_known else None,
                    "rpc_calls": rpc_calls,
                    "cache_inits": cache_inits,
                    "checks_scope": scope,
                    "ready_on_first_check": first_ready,
                }
        except (StalePage, RuntimeError) as error:
            if not _navigation_error(error):
                raise
            navigation_resets += 1
            context_resets += 1
        if navigation_resets + cache_inits > 32:
            raise RuntimeError("Readiness interrupted by repeated document/context resets")
    if not evals_known:
        scope = "unknown"
    elif navigation_resets:
        scope = "partial_after_reset"
    else:
        scope = "complete"
    error = TimeoutError(
        f"Readiness condition did not match within {timeout_ms} ms (wait_status=TIMEOUT)"
    )
    # Recorded on the exception so callers can log the wait outcome without
    # turning a timeout into a pass verdict, and without replaying any input.
    error.wait_status = "TIMEOUT"
    error.wait_ms = round((time.monotonic() - start) * 1000)
    error.checks = page_evals if evals_known else None
    error.rpc_calls = rpc_calls
    error.cache_inits = cache_inits
    error.checks_scope = scope
    raise error
