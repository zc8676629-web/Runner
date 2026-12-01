"""为滚动容器和日历等控件提供可见性辅助，实际输入仍需页面保护检查。"""

import json
import math
import re
import time
from datetime import date


class InteractionError(ValueError):
    """An explicit target is ambiguous, unavailable, covered, or not reachable."""


PUBLIC_CONTROL_ROLES = frozenset(
    {
        "button",
        "link",
        "checkbox",
        "radio",
        "switch",
        "tab",
        "menuitem",
        "menuitemradio",
        "option",
    }
)


CONTROL_SCROLL = r"""(args => {
  const shown=e=>e?.isConnected && !e.closest('[aria-hidden="true"],[inert]') &&
    e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true});
  const roots=[...document.querySelectorAll(args.scope)].filter(shown);
  if(roots.length!==1)return {error:'Expected one displayed control scope'};
  const root=roots[0],cache=window.__jevFast,norm=s=>String(s||'').replace(/\s+/g,'');
  if(typeof cache?.name!=='function' || typeof cache?.role!=='function' ||
     typeof cache?.registerControl!=='function')
    return {error:'Observe the page before revealing a control'};
  const document_key=[performance.timeOrigin,location.href];
  if(args.document_key && JSON.stringify(document_key)!==JSON.stringify(args.document_key))
    return {error:'Control reveal document changed'};
  const publicControl=e=>{
    if(e.tagName==='INPUT')return ['button','submit','reset','image','checkbox','radio'].includes(e.type);
    if(['TEXTAREA','SELECT'].includes(e.tagName) || e.isContentEditable===true)return false;
    return ['button','link','checkbox','radio','switch','tab','menuitem','menuitemradio','option']
      .includes(cache.role(e));
  };
  const candidates=[...root.querySelectorAll(args.selector||'*')];
  if(!args.selector || root.matches(args.selector))candidates.unshift(root);
  const nodes=candidates.filter(e=>{
    // Reject private and ordinary editable fields before any accessible-name getter.
    if(!shown(e) || !publicControl(e) || e.matches(':disabled') ||
       e.closest('[aria-disabled="true"],[inert]'))return false;
    if(args.role && cache.role(e)!==args.role)return false;
    if(args.name) {
      const name=norm(cache.name(e)),expected=norm(args.name);
      if(args.match==='contains' ? !name.includes(expected) : name!==expected)return false;
    }
    return true;
  });
  if(nodes.length!==1)return {error:'Expected one displayed public control',matches:nodes.length};
  const e=nodes[0],label=cache.name(e),role=cache.role(e),r=e.getBoundingClientRect();
  if(r.width<=0 || r.height<=0)return {error:'Control has no displayed geometry'};
  if(args.node!==undefined && args.node!==null && cache.nodes?.get(args.node)!==e)
    return {error:'Observed control node was replaced'};
  const node=cache.registerControl(e);
  if(!Number.isInteger(node) || node<1)return {error:'Public control identity could not be registered'};
  const identity={node,document_key,label,role};
  const clipped=element=>{
    const rect=element.getBoundingClientRect();
    let left=Math.max(0,rect.left),right=Math.min(innerWidth,rect.right),
      top=Math.max(0,rect.top),bottom=Math.min(innerHeight,rect.bottom);
    for(let p=element.parentElement;p;p=p.parentElement) {
      const style=getComputedStyle(p),box=p.getBoundingClientRect();
      if(/auto|scroll|hidden|clip/.test(style.overflowX)) {
        left=Math.max(left,box.left);right=Math.min(right,box.right);
      }
      if(/auto|scroll|hidden|clip/.test(style.overflowY)) {
        top=Math.max(top,box.top);bottom=Math.min(bottom,box.bottom);
      }
    }
    return {left,right,top,bottom};
  };
  const box=clipped(e),cx=r.left+r.width/2,cy=r.top+r.height/2;
  if(cx>=box.left && cx<box.right && cy>=box.top && cy<box.bottom) {
    if(e.contains(document.elementFromPoint(cx,cy)))return {ok:true,...identity};
    return {error:'Control center is covered inside its viewport'};
  }
  if(cx<box.left || cx>=box.right)return {error:'Control requires unsupported horizontal scrolling'};
  let depth=0;
  for(let p=e.parentElement;p && (p===root || root.contains(p));p=p.parentElement) {
    depth++;
    const style=getComputedStyle(p);
    if((/^(auto|scroll)$/.test(style.overflowY) || p===document.scrollingElement) &&
       p.scrollHeight>p.clientHeight+2) {
      const area=clipped(p);
      if(area.right-area.left>=10 && area.bottom-area.top>=10) {
        const x=area.right-Math.min(12,(area.right-area.left)/2),y=(area.top+area.bottom)/2;
        const delta=Math.round(Math.max(-560,Math.min(560,cy-y)));
        if(Math.abs(delta)<=4)return {error:'Scrolling cannot uncover the control'};
        if((delta<0 && p.scrollTop>0) ||
           (delta>0 && p.scrollTop<p.scrollHeight-p.clientHeight-2)) {
          if(!p.contains(document.elementFromPoint(x,y)))return {error:'Control scroll point is covered'};
          return {ok:false,x,y,delta,before:p.scrollTop,container:[depth,p.tagName,p.id],...identity};
        }
      }
    }
    if(p===root)break;
  }
  return {error:'No bounded scroll ancestor can reach the control'};
})"""


FIELD_SCROLL = r"""(args => {
  const roots=[...document.querySelectorAll(args.scope)].filter(e=>
    e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}));
  if (roots.length!==1) return {error:'Expected one visible scope'};
  const root=roots[0], norm=s=>String(s||'').replace(/\s+/g,'');
  const fields=[...root.querySelectorAll('input,textarea,[contenteditable="true"]')]
    .filter(e=>!['password','file','hidden'].includes(e.type));
  let nodes;
  if (args.node!==null) {
    const e=window.__jevFast?.nodes.get(args.node);
    nodes=e && root.contains(e) && fields.includes(e) ? [e] : [];
  } else if (args.placeholder!==null) {
    nodes=fields.filter(e=>e.getAttribute('placeholder')===args.placeholder);
  } else {
    nodes=fields.filter(e=>{
      const names=[e.getAttribute('aria-label'),...[...(e.labels||[])].map(l=>l.textContent)];
      const ids=(e.getAttribute('aria-labelledby')||'').split(/\s+/).filter(Boolean);
      if (ids.length) names.push(ids.map(id=>document.getElementById(id)?.textContent||'').join(' '));
      return names.some(name=>norm(name)===norm(args.label));
    });
  }
  if (nodes.length!==1) return {error:'Expected one matching field',matches:nodes.length};
  const e=nodes[0];
  if (!e.isConnected || e.matches(':disabled') || e.closest('[aria-disabled="true"],[inert]') ||
      !e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}))
    return {error:'Field is unavailable'};
  const r=e.getBoundingClientRect(), cx=r.x+r.width/2, cy=r.y+r.height/2;
  if (r.width && r.height && cx>=0 && cy>=0 && cx<innerWidth && cy<innerHeight &&
      e.contains(document.elementFromPoint(cx,cy))) return {ok:true};
  let depth=0;
  for (let p=e.parentElement;p;p=p.parentElement) {
    depth++;
    if (!/^(auto|scroll)$/.test(getComputedStyle(p).overflowY) || p.scrollHeight<=p.clientHeight+2)
      continue;
    const pr=p.getBoundingClientRect();
    let left=Math.max(pr.left,0),right=Math.min(pr.right,innerWidth);
    let top=Math.max(pr.top,0),bottom=Math.min(pr.bottom,innerHeight);
    for (let a=p.parentElement;a;a=a.parentElement) {
      const cs=getComputedStyle(a), ar=a.getBoundingClientRect();
      if (/^(auto|scroll|hidden|clip)$/.test(cs.overflowY)) {
        top=Math.max(top,ar.top);bottom=Math.min(bottom,ar.bottom);
      }
      if (/^(auto|scroll|hidden|clip)$/.test(cs.overflowX)) {
        left=Math.max(left,ar.left);right=Math.min(right,ar.right);
      }
    }
    if (right-left<10 || bottom-top<10) continue;
    const x=right-Math.min(12,(right-left)/2), y=(top+bottom)/2;
    const delta=Math.round(Math.max(-560,Math.min(560,cy-y)));
    if (Math.abs(delta)<=4) return {error:'Field is covered; scrolling cannot resolve it'};
    if ((delta<0 && p.scrollTop<=0) ||
        (delta>0 && p.scrollTop>=p.scrollHeight-p.clientHeight-2)) continue;
    if (!p.contains(document.elementFromPoint(x,y))) return {error:'Scroll point is covered'};
    return {ok:false,x,y,delta,before:p.scrollTop,container:[depth,p.tagName,p.id]};
  }
  return {error:'No visible scroll ancestor can reach the field'};
})"""

SCROLL_TOP = r"""(args => {
  const visible=e=>e.isConnected &&
    e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true});
  const roots=[...document.querySelectorAll(args.scope)].filter(visible);
  if (roots.length!==1) return {error:'Expected one visible scope'};
  const root=roots[0], fields=[...root.querySelectorAll(args.field_selector)];
  if (root.matches(args.field_selector)) fields.unshift(root);
  if (fields.length!==1) return {error:'Expected one matching field',matches:fields.length};
  const field=fields[0];
  if (!visible(field) || !field.matches('input,textarea,[contenteditable="true"]') ||
      ['password','file','hidden'].includes(field.type) || field.matches(':disabled') ||
      field.closest('[aria-disabled="true"],[aria-hidden="true"],[inert]'))
    return {error:'Field is unavailable'};
  let depth=0;
  for(let p=field.parentElement;p;p=p.parentElement) {
    depth++;
    if (/^(auto|scroll)$/.test(getComputedStyle(p).overflowY) &&
        p.scrollHeight>p.clientHeight+2) {
      if (p.scrollTop<=1) return {ok:true};
      const pr=p.getBoundingClientRect();
      let left=Math.max(pr.left,0),right=Math.min(pr.right,innerWidth),
        top=Math.max(pr.top,0),bottom=Math.min(pr.bottom,innerHeight);
      for(let a=p.parentElement;a;a=a.parentElement) {
        const cs=getComputedStyle(a), ar=a.getBoundingClientRect();
        if (/^(auto|scroll|hidden|clip)$/.test(cs.overflowY)) {
          top=Math.max(top,ar.top);bottom=Math.min(bottom,ar.bottom);
        }
        if (/^(auto|scroll|hidden|clip)$/.test(cs.overflowX)) {
          left=Math.max(left,ar.left);right=Math.min(right,ar.right);
        }
      }
      if(right-left<10 || bottom-top<10) return {error:'Scroll container is not visible'};
      const x=right-Math.min(12,(right-left)/2), y=(top+bottom)/2;
      if(!p.contains(document.elementFromPoint(x,y))) return {error:'Scroll point is covered'};
      return {ok:false,x,y,delta:-Math.ceil(Math.min(560,p.scrollTop+40)),
        before:p.scrollTop,container:[depth,p.tagName,p.id]};
    }
    if(p===root) break;
  }
  return {ok:true};
})"""

CALENDAR_NODES = r"""(args => {
  const visible=e=>e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true});
  const roots=[...document.querySelectorAll(args.scope)].filter(visible);
  if (roots.length!==1) return {error:'Expected one visible calendar scope'};
  let cells=[...roots[0].querySelectorAll('[title]')].filter(e=>
    e.getAttribute('title')===args.title && visible(e) && !e.matches(':disabled') &&
    !e.closest('[aria-disabled="true"],[inert],.ant-picker-cell-disabled'));
  const inView=cells.filter(e=>e.classList.contains('ant-picker-cell-in-view'));
  if (inView.length) cells=inView;
  if (cells.length!==1) return {error:'Expected one available ISO calendar cell',matches:cells.length};
  const cell=cells[0], cache=window.__jevFast;
  if (!cache) return {error:'Observe the page before resolving calendar nodes'};
  const nodes=args.nodes.filter(id=>{
    const e=cache.nodes.get(id);
    return e?.isConnected && visible(e) && (cell===e || cell.contains(e));
  });
  return {nodes};
})"""


def _scope(scope):
    if not isinstance(scope, str) or not scope.strip():
        raise ValueError("Supply an explicit nonempty CSS scope")


def _evaluate(browser, expression, args):
    result = browser.evaluate(expression + "(" + json.dumps(args) + ")")
    if not isinstance(result, dict):
        raise InteractionError("Target resolution did not return a current DOM result")
    if result.get("error"):
        raise InteractionError(result["error"])
    return result


def ensure_field_visible(
    browser, *, scope, label=None, placeholder=None, node=None, max_scrolls=3, settle_seconds=0.12
):
    """Reveal one explicit field by native wheel input, without filling it.

    Supply exactly one locator. ``node`` must be an existing observed node ID;
    label matching ignores whitespace, while placeholders match exactly.
    Failures stop without replaying any wheel event. Returns the scroll count.
    """
    _scope(scope)
    if sum(value is not None for value in (label, placeholder, node)) != 1:
        raise ValueError("Supply exactly one of label, placeholder, or node")
    if node is not None and (type(node) is not int or node < 1):
        raise ValueError("node must be a positive observed integer ID")
    if any(
        value is not None and (not isinstance(value, str) or not value.strip())
        for value in (label, placeholder)
    ):
        raise ValueError("Field labels and placeholders must be nonempty strings")
    if type(max_scrolls) is not int or max_scrolls < 0:
        raise ValueError("max_scrolls must be a nonnegative integer")
    if not isinstance(settle_seconds, (int, float)) or not 0 <= settle_seconds <= 1:
        raise ValueError("settle_seconds must be between zero and one second")
    args = {"scope": scope, "label": label, "placeholder": placeholder, "node": node}
    previous = None
    for scrolls in range(max_scrolls + 1):
        info = _evaluate(browser, FIELD_SCROLL, args)
        if info.get("ok") is True:
            return {"scrolls": scrolls}
        if previous and (info.get("container"), info.get("before")) == previous:
            raise InteractionError("Native wheel made no progress; inspect the current state")
        if scrolls == max_scrolls:
            raise InteractionError("Field did not become visible within the scroll budget")
        if not all(key in info for key in ("x", "y", "delta", "before", "container")):
            raise InteractionError("Missing native wheel geometry")
        previous = (info["container"], info["before"])
        browser.call(
            "Input.dispatchMouseEvent",
            type="mouseWheel",
            x=info["x"],
            y=info["y"],
            deltaX=0,
            deltaY=info["delta"],
        )
        if settle_seconds:
            time.sleep(settle_seconds)
        browser.observe(screenshot=False)
    raise AssertionError("Unreachable scroll loop")


def ensure_control_visible(
    browser,
    *,
    scope,
    selector=None,
    name=None,
    role=None,
    match="exact",
    node=None,
    document_key=None,
    max_scrolls=4,
    settle_seconds=0.05,
    on_event=None,
):
    """Reveal one explicit public control with bounded native wheel input only.

    Every wheel is journalled before dispatch when on_event is supplied. A lost
    response/observation stops without replay. The caller must take a fresh
    snapshot and perform normal hit testing before a later click.
    """
    _scope(scope)
    if not selector and not name:
        raise ValueError("Control reveal requires an explicit selector or name")
    if any(
        value is not None and (type(value) is not str or not value.strip() or len(value) > 2000)
        for value in (selector, name)
    ):
        raise ValueError("Control selectors and names must be bounded nonempty strings")
    if role is not None and (type(role) is not str or role not in PUBLIC_CONTROL_ROLES):
        raise ValueError("Control reveal only supports public click roles")
    if type(match) is not str or match not in {"exact", "contains"}:
        raise ValueError("Control name match must be exact or contains")
    if type(max_scrolls) is not int or not 0 <= max_scrolls <= 8:
        raise ValueError("Control scroll budget must be between zero and eight")
    if type(settle_seconds) not in {int, float} or not 0 <= settle_seconds <= 1:
        raise ValueError("Control settle time must be between zero and one second")
    if on_event is not None and not callable(on_event):
        raise ValueError("Control scroll journal must be callable")
    if node is not None and (type(node) is not int or node < 1):
        raise ValueError("Control node must be a positive observed identity")
    if (node is None) != (document_key is None):
        raise ValueError("Control node and document key must be supplied together")
    if document_key is not None and (
        type(document_key) is not list
        or len(document_key) != 2
        or type(document_key[0]) not in {int, float}
        or not math.isfinite(document_key[0])
        or type(document_key[1]) is not str
    ):
        raise ValueError("Control document key must come from an observation")
    args = {
        "scope": scope,
        "selector": selector,
        "name": name,
        "role": role,
        "match": match,
        "node": node,
        "document_key": document_key,
    }
    previous = None

    def notify(event):
        if on_event is not None:
            on_event(dict(event))

    for scrolls in range(max_scrolls + 1):
        try:
            info = _evaluate(browser, CONTROL_SCROLL, args)
        except BaseException:
            if previous is not None:
                previous.update(
                    status="uncertain",
                    reason="Control observation after native wheel was not confirmed",
                )
                notify(previous)
            raise
        if (
            type(info.get("node")) is not int
            or info["node"] < 1
            or type(info.get("document_key")) is not list
            or len(info["document_key"]) != 2
        ):
            if previous is not None:
                previous.update(
                    status="uncertain",
                    reason="Control identity after native wheel was not confirmed",
                )
                notify(previous)
            raise InteractionError("Control reveal did not return an observed identity")
        if args["node"] is not None and (
            info["node"] != args["node"] or info["document_key"] != args["document_key"]
        ):
            if previous is not None:
                previous.update(
                    status="uncertain", reason="Control identity changed after native wheel"
                )
                notify(previous)
            raise InteractionError("Control identity changed during reveal")
        args.update(node=info["node"], document_key=info["document_key"])
        if previous is not None:
            if (
                info.get("ok") is not True
                and info.get("container") == previous["container"]
                and (info.get("before", previous["before"]) - previous["before"])
                * previous["delta"]
                <= 0
            ):
                previous.update(status="uncertain", reason="Native wheel made no progress")
                notify(previous)
                raise InteractionError("Native wheel made no progress toward the control")
            previous["status"] = "verified"
            notify(previous)
        if info.get("ok") is True:
            return {
                "scrolls": scrolls,
                "target": {
                    "node": info["node"],
                    "label": info.get("label"),
                    "role": info.get("role"),
                },
            }
        if scrolls == max_scrolls:
            raise InteractionError("Control did not become clickable within the scroll budget")
        if not all(key in info for key in ("x", "y", "delta", "before", "container")):
            raise InteractionError("Missing native control wheel geometry")
        if (
            any(
                type(info[key]) not in {int, float} or not math.isfinite(info[key])
                for key in ("x", "y", "delta", "before")
            )
            or not 0 < abs(info["delta"]) <= 560
        ):
            raise InteractionError("Invalid bounded native control wheel geometry")
        event = {
            "id": f"control_scroll_{scrolls + 1}",
            "status": "armed",
            **{key: info[key] for key in ("x", "y", "delta", "before", "container")},
            "target": {"node": info["node"], "label": info.get("label"), "role": info.get("role")},
        }
        notify(event)
        try:
            browser.call(
                "Input.dispatchMouseEvent",
                type="mouseWheel",
                x=info["x"],
                y=info["y"],
                deltaX=0,
                deltaY=info["delta"],
            )
            event["status"] = "dispatched"
            notify(event)
            if settle_seconds:
                time.sleep(settle_seconds)
            browser.observe(screenshot=False)
        except BaseException:
            event.update(
                status="uncertain", reason="Native wheel or its observation was not confirmed"
            )
            notify(event)
            raise
        previous = event
    raise AssertionError("Unreachable control scroll loop")


def reset_scroll_top(browser, *, scope, field_selector, max_scrolls=3):
    """Reset one field's nearest scroll ancestor with bounded native wheel input.

    The field need not be in the viewport. Its explicit scope bounds ancestor
    lookup, and an already unscrolled container needs no input. The resolver
    only reads geometry; transport failures are propagated without input replay.
    """
    _scope(scope)
    if not isinstance(field_selector, str) or not field_selector.strip():
        raise ValueError("Supply an explicit nonempty field_selector")
    if type(max_scrolls) is not int or max_scrolls < 0:
        raise ValueError("max_scrolls must be a nonnegative integer")
    args = {"scope": scope, "field_selector": field_selector}
    previous = None
    for scrolls in range(max_scrolls + 1):
        info = _evaluate(browser, SCROLL_TOP, args)
        if info.get("ok") is True:
            return {"scrolls": scrolls}
        if not all(key in info for key in ("x", "y", "delta", "before", "container")):
            raise InteractionError("Missing native wheel geometry")
        if previous and (info["container"] != previous[0] or info["before"] >= previous[1]):
            raise InteractionError("Native wheel made no progress toward the scroll top")
        if scrolls == max_scrolls:
            raise InteractionError("Scroll top was not reached within the scroll budget")
        if info["delta"] >= 0:
            raise InteractionError("Scroll-top input must move upward")
        previous = (info["container"], info["before"])
        browser.call(
            "Input.dispatchMouseEvent",
            type="mouseWheel",
            x=info["x"],
            y=info["y"],
            deltaX=0,
            deltaY=info["delta"],
        )
        time.sleep(0.12)
    raise AssertionError("Unreachable scroll loop")


def click_calendar_title(browser, title, *, scope):
    """Click one observed ISO month/day cell once; the caller verifies selection.

    Supports HTML/ARIA availability and Ant Design's disabled/in-view cell
    classes. Ambiguous titles or candidate nodes fail without any click. A stale
    decision is propagated; callers must inspect before attempting more input.
    """
    _scope(scope)
    if not isinstance(title, str) or not re.fullmatch(r"\d{4}-\d{2}(?:-\d{2})?", title):
        raise ValueError("Supply a full ISO YYYY-MM or YYYY-MM-DD title")
    date.fromisoformat(title + "-01" if len(title) == 7 else title)
    page = browser.observe(screenshot=False)
    actions = [a for a in page["actions"] if a["kind"] == "click" and type(a.get("node")) is int]
    info = _evaluate(
        browser,
        CALENDAR_NODES,
        {"scope": scope, "title": title, "nodes": sorted({a["node"] for a in actions})},
    )
    nodes = set(info.get("nodes", []))
    matches = [a for a in actions if a["node"] in nodes]
    if len(matches) != 1:
        raise InteractionError("Expected one observed click candidate for the ISO calendar title")
    action = matches[0]
    receipt = browser.act(action, page)
    return {"action": action, "receipt": receipt}
