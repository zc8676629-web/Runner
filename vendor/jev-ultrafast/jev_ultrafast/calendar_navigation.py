"""按观察到的日历标题有限导航月份，失败保留阶段和现场信息。"""

import json
import re
import time
from copy import deepcopy
from datetime import date

from .interaction import InteractionError, click_calendar_title
from .readiness import validate_condition, wait_for_condition

READ_CALENDAR = r"""(args => {
  const visible=e=>e?.isConnected && e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true});
  const available=e=>visible(e) && !e.matches(':disabled') &&
    !e.closest('[aria-disabled="true"],[inert],.ant-picker-cell-disabled');
  const roots=[...document.querySelectorAll(args.scope)].filter(visible);
  if(roots.length!==1)return {error:'Expected one visible calendar picker'};
  const root=roots[0],cache=window.__jevFast;
  if(!cache)return {error:'Observe calendar controls before navigation'};
  const panels=[...root.querySelectorAll('.ant-picker-panel')].filter(visible);
  if(!panels.length || panels.length>2)return {error:'Expected one or two visible calendar panels'};
  const headers=panels.map((panel,index)=>{
    const header=panel.querySelector('.ant-picker-header');
    const year=header?.querySelector('.ant-picker-year-btn');
    const month=header?.querySelector('.ant-picker-month-btn');
    const mode=panel.querySelector('.ant-picker-month-panel') ? 'month' :
      panel.querySelector('.ant-picker-date-panel') ? 'date' : 'unsupported';
    return {index,mode,year_text:String(year?.textContent||header?.textContent||'').trim(),
      month_text:String(month?.textContent||'').trim()};
  });
  const controls=[];
  for(const [index,panel] of panels.entries()) {
    for(const [className,direction,unit] of [
      ['ant-picker-header-prev-btn',-1,1],['ant-picker-header-next-btn',1,1],
      ['ant-picker-header-super-prev-btn',-1,12],['ant-picker-header-super-next-btn',1,12]]) {
      for(const button of panel.querySelectorAll('.'+className)) {
        if(!available(button))continue;
        const r=button.getBoundingClientRect(),x=r.x+r.width/2,y=r.y+r.height/2;
        if(!r.width || !r.height || x<0 || y<0 || x>=innerWidth || y>=innerHeight ||
           !button.contains(document.elementFromPoint(x,y)))continue;
        const nodes=args.nodes.filter(id=>{
          const node=cache.nodes.get(id);return available(node) && (node===button || button.contains(node));
        });
        controls.push({panel:index,direction,unit,nodes});
      }
    }
  }
  let cells=[...root.querySelectorAll('[title]')].filter(cell=>
    visible(cell) && cell.getAttribute('title')===args.title);
  const disabled=cells.filter(cell=>!available(cell));
  cells=cells.filter(available);
  const inView=cells.filter(cell=>cell.classList.contains('ant-picker-cell-in-view'));
  if(inView.length)cells=inView;
  // An adjacent-month duplicate is discarded in favor of the in-view cell.
  // Two physically distinct in-view targets remain ambiguous and are refused.
  cells=[...new Set(cells)];
  return {headers,signature:JSON.stringify(headers),controls,available_count:cells.length,
    disabled_count:disabled.length};
})"""

WAIT_HEADER = r"""(args => new Promise(resolve=>{
  let observer=null,timer=null,deadline=null,done=false;
  const finish=value=>{if(done)return;done=true;observer?.disconnect();clearInterval(timer);
    clearTimeout(deadline);resolve(value);};
  const read=()=>{
    try{
      const roots=[...document.querySelectorAll(args.scope)].filter(e=>e.isConnected &&
        e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}));
      if(roots.length!==1)return finish({error:'Calendar picker changed during navigation'});
      const headers=[...roots[0].querySelectorAll('.ant-picker-panel')].filter(e=>
        e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true})).map((panel,index)=>{
          const header=panel.querySelector('.ant-picker-header');
          return {index,mode:panel.querySelector('.ant-picker-month-panel')?'month':
            panel.querySelector('.ant-picker-date-panel')?'date':'unsupported',
            year_text:String(header?.querySelector('.ant-picker-year-btn')?.textContent||
              header?.textContent||'').trim(),
            month_text:String(header?.querySelector('.ant-picker-month-btn')?.textContent||'').trim()};
        });
      const signature=JSON.stringify(headers);
      if(signature!==args.before)finish({changed:true,signature});
    }catch(error){finish({error:String(error)});}
  };
  observer=new MutationObserver(read);observer.observe(document.documentElement,
    {subtree:true,childList:true,characterData:true,attributes:true});
  timer=setInterval(read,args.interval_ms);
  deadline=setTimeout(()=>finish({changed:false}),args.timeout_ms);read();
}))"""


class CalendarNavigationError(InteractionError):
    """Calendar input stopped; log preserves armed/uncertain actions for recovery."""

    def __init__(self, message, log=()):
        super().__init__(message)
        self.log = deepcopy(list(log))


def _title(title):
    if type(title) is not str or not re.fullmatch(r"\d{4}-\d{2}(?:-\d{2})?", title):
        raise ValueError("Calendar title must be full ISO YYYY-MM or YYYY-MM-DD")
    parsed = date.fromisoformat(title + "-01" if len(title) == 7 else title)
    return parsed, "month" if len(title) == 7 else "date"


def _month(text):
    numeric = re.search(r"(?<!\d)(\d{1,2})(?:月|\b)", text)
    if numeric and 1 <= int(numeric.group(1)) <= 12:
        return int(numeric.group(1))
    normalized = text.strip().lower().rstrip(".")
    english = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
    for index, month in enumerate(english, 1):
        if normalized.startswith(month):
            return index
    chinese = ["一", "二", "三", "四", "五", "六", "七", "八", "九", "十", "十一", "十二"]
    if normalized.removesuffix("月") in chinese:
        return chinese.index(normalized.removesuffix("月")) + 1
    raise CalendarNavigationError("Observed calendar month header was not readable")


def _panels(info, mode):
    parsed = []
    for header in info.get("headers", []):
        if type(header) is not dict or header.get("mode") != mode:
            raise CalendarNavigationError(
                "Calendar panel mode does not match requested month/date title"
            )
        year = re.search(r"(?<!\d)(\d{4})(?!\d)", str(header.get("year_text", "")))
        if not year:
            raise CalendarNavigationError("Observed calendar year header was not readable")
        parsed.append(
            {
                **header,
                "year": int(year.group(1)),
                "month": _month(str(header.get("month_text", ""))) if mode == "date" else 1,
            }
        )
    if not 1 <= len(parsed) <= 2:
        raise CalendarNavigationError("Calendar has no unique observed panel headers")
    return parsed


def _read(browser, title, scope):
    page = browser.observe(screenshot=False)
    actions = [
        action
        for action in page["actions"]
        if action.get("kind") == "click" and type(action.get("node")) is int
    ]
    info = browser.evaluate(
        READ_CALENDAR
        + "("
        + json.dumps(
            {
                "scope": scope,
                "title": title,
                "nodes": sorted({action["node"] for action in actions}),
            }
        )
        + ")"
    )
    if type(info) is not dict or info.get("error"):
        raise CalendarNavigationError(
            info.get("error") if type(info) is dict else "Calendar was not observable"
        )
    return page, actions, info


def _navigation(info, actions, panels, target, mode):
    def number(panel):
        return panel["year"] * 12 + panel["month"] - 1

    target_number = target.year * 12 + target.month - 1
    ordered = sorted(panels, key=number)
    if mode == "month":
        direction = -1 if target.year < ordered[0]["year"] else 1
        anchor = ordered[0] if direction == -1 else ordered[-1]
        distance = abs(target.year - anchor["year"]) * 12
        units = (12,)
    else:
        direction = -1 if target_number < number(ordered[0]) else 1
        anchor = ordered[0] if direction == -1 else ordered[-1]
        distance = abs(target_number - number(anchor))
        units = (12, 1) if distance >= 12 else (1,)
    controls = [
        control
        for control in info.get("controls", [])
        if control.get("panel") == anchor["index"] and control.get("direction") == direction
    ]
    for unit in units:
        matching = [control for control in controls if control.get("unit") == unit]
        nodes = {node for control in matching for node in control.get("nodes", [])}
        offered = [action for action in actions if action["node"] in nodes]
        if len(matching) == 1 and len(offered) == 1:
            return offered[0], {"direction": direction, "unit": unit, "before": info["signature"]}
        if matching:
            raise CalendarNavigationError("Calendar navigation control is ambiguous")
    raise CalendarNavigationError("No unique enabled calendar navigation control was observed")


def navigate_calendar_title(
    browser,
    title,
    *,
    scope=".ant-picker-dropdown",
    max_months=36,
    on_event=None,
    after=None,
    timeout_ms=3000,
    interval_ms=50,
):
    """Navigate to one explicit month/date then select it once, without replay.

    ``after`` verifies the actual input value or another declared outcome. Without
    it the final receipt is returned as dispatched, never business-verified.
    ``on_event`` is invoked synchronously at armed/dispatched/verified/uncertain;
    persist armed before returning from that callback. The caller opens the picker.
    """
    target, mode = _title(title)
    if type(scope) is not str or not scope.strip():
        raise ValueError("Calendar scope must be a nonempty string")
    if type(max_months) is not int or not 0 <= max_months <= 36:
        raise ValueError("max_months must be an integer from 0 through 36")
    if type(timeout_ms) is not int or not 1 <= timeout_ms <= 20000:
        raise ValueError("Calendar timeout_ms must be from 1 through 20000")
    if type(interval_ms) is not int or not 1 <= interval_ms <= 1000:
        raise ValueError("Calendar interval_ms must be from 1 through 1000")
    if on_event is not None and not callable(on_event):
        raise ValueError("Calendar on_event must be callable")
    if after is not None:
        validate_condition(after, allow_refs=False)
    log, seen, initial_distance, previous_distance = [], set(), None, None

    def notify(record, status):
        record["status"], record["updated_at_ms"] = status, time.time() * 1000
        if on_event is not None:
            on_event(deepcopy(record))

    try:
        for _ in range(max_months + 1):
            page, actions, info = _read(browser, title, scope)
            panels = _panels(info, mode)
            distances = [
                abs(target.year - panel["year"]) * 12
                if mode == "month"
                else abs(target.year * 12 + target.month - (panel["year"] * 12 + panel["month"]))
                for panel in panels
            ]
            if initial_distance is None:
                initial_distance = min(distances)
                if initial_distance > max_months:
                    raise CalendarNavigationError(
                        "Requested calendar title exceeds maximum month span"
                    )
            if previous_distance is not None and min(distances) >= previous_distance:
                raise CalendarNavigationError(
                    "Calendar navigation did not move toward the target month"
                )
            if info.get("available_count", 0) > 1:
                raise CalendarNavigationError(
                    "ISO title has multiple available in-view calendar cells"
                )
            if info.get("available_count") == 1:
                record = {
                    "id": f"calendar_{len(log) + 1}",
                    "op": "select",
                    "title": title,
                    "scope": scope,
                    "before": info["signature"],
                }
                log.append(record)
                notify(record, "armed")
                try:
                    receipt = click_calendar_title(browser, title, scope=scope)
                    record["receipt"] = deepcopy(receipt)
                    notify(record, "dispatched")
                    if after is not None:
                        outcome = wait_for_condition(
                            browser, after, timeout_ms=timeout_ms, interval_ms=interval_ms
                        )
                        if type(outcome) is not dict or outcome.get("matched") is not True:
                            raise CalendarNavigationError(
                                "Selected calendar field outcome was not verified"
                            )
                        notify(record, "verified")
                except BaseException:
                    notify(record, "uncertain")
                    raise
                return {
                    "status": "verified" if after is not None else "dispatched",
                    "title": title,
                    "receipt": receipt,
                    "log": deepcopy(log),
                }
            if info.get("disabled_count", 0):
                raise CalendarNavigationError(
                    "Requested calendar title is disabled or outside allowed range"
                )
            if min(distances) == 0:
                raise CalendarNavigationError(
                    "Target month is visible but exact available ISO cell is absent"
                )
            if info["signature"] in seen:
                raise CalendarNavigationError(
                    "Calendar headers repeated; navigation made no progress"
                )
            seen.add(info["signature"])
            previous_distance = min(distances)
            action, navigation = _navigation(info, actions, panels, target, mode)
            record = {
                "id": f"calendar_{len(log) + 1}",
                "op": "navigate",
                "title": title,
                "scope": scope,
                "target": {"id": action["id"], "node": action["node"]},
                **navigation,
            }
            log.append(record)
            notify(record, "armed")
            try:
                record["receipt"] = browser.act(action, page)
                notify(record, "dispatched")
                args = {
                    "scope": scope,
                    "before": info["signature"],
                    "timeout_ms": timeout_ms,
                    "interval_ms": interval_ms,
                }
                response = browser.call(
                    "Runtime.evaluate",
                    expression=WAIT_HEADER + "(" + json.dumps(args) + ")",
                    awaitPromise=True,
                    returnByValue=True,
                    _response_timeout=timeout_ms / 1000 + 5,
                )
                if type(response) is not dict or response.get("exceptionDetails"):
                    raise CalendarNavigationError("Calendar header observation was interrupted")
                outcome = response.get("result", {}).get("value")
                if type(outcome) is not dict or outcome.get("changed") is not True:
                    raise CalendarNavigationError(
                        "Native calendar navigation did not change its headers"
                    )
                record["after"] = outcome["signature"]
                notify(record, "verified")
            except BaseException:
                notify(record, "uncertain")
                raise
        raise CalendarNavigationError("Calendar title was not reached within the navigation budget")
    except BaseException as error:
        if isinstance(error, (KeyboardInterrupt, SystemExit)):
            raise
        raise CalendarNavigationError(str(error), log) from error
