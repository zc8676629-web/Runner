"""从当前页面读取确定性断言所需的事实，并核对检查来源与目标范围。"""

from __future__ import annotations

import copy
import hashlib
import json
import math

from .evidence import CaptureIdentity


class InspectionError(ValueError):
    """The supplied observation definition is not supported pure JSON."""


INSPECT_EXPRESSION = r"""(args => {
  const output={facts:Object.create(null),identity:Object.create(null),errors:Object.create(null)};
  const shown=e=>e?.isConnected && e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true});
  const privateField=e=>e.tagName==='INPUT' && ['password','file','hidden'].includes(String(e.type).toLowerCase());
  let totalText=0;
  const read=source=>{
    let roots;
    try {roots=[...document.querySelectorAll(source.scope)].filter(shown);}
    catch {return {error:'invalid_scope_selector'};}
    if(roots.length!==1)return {error:'scope_not_unique'};
    const root=roots[0];
    let nodes;
    try {
      nodes=[...root.querySelectorAll(source.selector)].filter(shown);
      if(root.matches(source.selector) && shown(root))nodes.unshift(root);
    } catch {return {error:'invalid_element_selector'};}
    if(source.name!==undefined) {
      if(typeof window.__jevFast?.name!=='function')return {error:'accessible_name_reader_unavailable'};
      const normalized=s=>String(s||'').replace(/\s+/g,'');
      nodes=nodes.filter(e=>!privateField(e) && (source.match==='contains'?
        normalized(window.__jevFast.name(e)).includes(normalized(source.name)):
        normalized(window.__jevFast.name(e))===normalized(source.name)));
    }
    if(source.count)return {value:nodes.length};
    let e;
    if(source.index!==undefined) {
      if(source.index>=nodes.length)return {error:'index_not_observed'};
      e=nodes[source.index];
    } else {
      if(nodes.length!==1)return {error:'element_not_unique'};
      e=nodes[0];
    }
    if(privateField(e))return {error:'private_field'};
    const attribute=source.attribute||'text';
    let value;
    if(attribute==='text')value=typeof e.innerText==='string'?e.innerText:e.textContent;
    else if(attribute==='own_text')value=[...e.childNodes].filter(n=>n.nodeType===3)
      .map(n=>n.nodeValue).join('');
    else if(attribute==='name') {
      if(typeof window.__jevFast?.name!=='function')return {error:'accessible_name_reader_unavailable'};
      value=window.__jevFast.name(e);
    }
    else if(attribute==='value') {
      if('value' in e)value=e.value;
      else if(e.isContentEditable)value=e.textContent;
      else return {error:'attribute_not_observed'};
    } else if(attribute==='checked') {
      if(e.tagName==='INPUT' && ['checkbox','radio'].includes(String(e.type).toLowerCase()) &&
         typeof e.checked==='boolean')value=e.checked;
      else {
        const checked=e.getAttribute('aria-checked');
        if(!['true','false'].includes(checked))return {error:'attribute_not_observed'};
        value=checked==='true';
      }
    } else if(attribute==='selected') {
      if(e.tagName==='OPTION' && typeof e.selected==='boolean')value=e.selected;
      else {
        const selected=e.getAttribute('aria-selected');
        if(!['true','false'].includes(selected))return {error:'attribute_not_observed'};
        value=selected==='true';
      }
    } else if(attribute==='alt' || attribute==='title')value=e.getAttribute(attribute);
    else return {error:'attribute_not_supported'};
    if(value===undefined || value===null)return {error:'attribute_not_observed'};
    if(typeof value==='string') {
      if(value.length>16000 || totalText+value.length>65536)return {error:'observation_size_limit'};
      totalText+=value.length;
      // Form values are exact input data: spaces can be part of the test.
      // Display text keeps its existing outer-whitespace normalization.
      if(attribute!=='value')value=value.trim();
      if(source.map_values!==undefined) {
        if(!Object.hasOwn(source.map_values,value))return {error:'mapping_not_observed'};
        value=source.map_values[value];
      }
    } else if(typeof value!=='boolean' && !(typeof value==='number' && Number.isFinite(value)))
      return {error:'attribute_not_observed'};
    return {value};
  };
  for(const section of ['facts','identity'])for(const [key,source] of Object.entries(args[section]||{})) {
    try {
      const result=read(source);
      if(result.error)output.errors[section+'.'+key]=result.error;
      else output[section][key]=section==='identity' && typeof result.value==='string'?
        result.value.trim():result.value;
    } catch {output.errors[section+'.'+key]='dom_read_failed';}
  }
  output.url=location.href;
  output.document_key=String(performance.timeOrigin);
  output.state_text=JSON.stringify(window.__jevFast?.pageKey?.() || null);
  return output;
})"""


def _json(value):
    def check(item):
        if type(item) in {str, bool, int} or item is None:
            return
        if type(item) is float and math.isfinite(item):
            return
        if type(item) is list:
            for child in item:
                check(child)
            return
        if type(item) is dict and all(type(key) is str for key in item):
            for child in item.values():
                check(child)
            return
        raise InspectionError("Observation definitions and binding values must be finite JSON")

    check(value)


def _source(source: dict, *, identity: bool = False) -> dict:
    supported = {"scope", "selector", "attribute", "count", "index", "map_values", "name", "match"}
    if type(source) is not dict or set(source) - supported:
        raise InspectionError("DOM source contains unsupported fields")
    _json(source)
    for name in ("scope", "selector"):
        value = source.get(name)
        if type(value) is not str or not value.strip() or len(value) > 2000:
            raise InspectionError("DOM sources require bounded scope and selector strings")
    if "name" in source and (
        type(source["name"]) is not str or not source["name"].strip() or len(source["name"]) > 2000
    ):
        raise InspectionError("Observed control name must be a bounded nonempty string")
    if "match" in source and ("name" not in source or source["match"] not in {"exact", "contains"}):
        raise InspectionError("Observed name match must be exact or contains and requires a name")
    attribute = source.get("attribute", "text")
    if type(attribute) is not str or attribute not in {
        "text",
        "own_text",
        "name",
        "value",
        "checked",
        "selected",
        "alt",
        "title",
    }:
        raise InspectionError("Unsupported observed attribute")
    if type(source.get("count", False)) is not bool:
        raise InspectionError("Observed count must be boolean")
    if "index" in source and (type(source["index"]) is not int or source["index"] < 0):
        raise InspectionError("Observed index must be a nonnegative integer")
    if source.get("count") and any(key in source for key in ("index", "attribute", "map_values")):
        raise InspectionError("Count cannot select an index, attribute or mapping")
    if "map_values" in source:
        mapping = source["map_values"]
        if (
            attribute not in {"text", "own_text", "name", "value", "alt", "title"}
            or type(mapping) is not dict
            or not 1 <= len(mapping) <= 64
        ):
            raise InspectionError("Observed mapping requires bounded string values")
        if any(
            type(key) is not str
            or not key.strip()
            or len(key) > 16000
            or type(value) is not str
            or not value.strip()
            or len(value) > 16000
            for key, value in mapping.items()
        ):
            raise InspectionError("Observed mapping requires bounded string values")
    if identity and (
        source.get("count") or attribute not in {"text", "own_text", "value", "alt", "title"}
    ):
        raise InspectionError("Business identity must come from DOM text, value, alt or title")
    return copy.deepcopy(source)


def _sources(sources: dict, *, identity: bool = False) -> dict:
    if type(sources) is not dict or len(sources) > 64:
        raise InspectionError("Observed sources must be a bounded object")
    if identity and (
        set(sources) - {"name", "platform", "object_id"}
        or not {"name", "platform"} <= sources.keys()
    ):
        raise InspectionError("Identity sources require DOM-derived name and platform")
    result = {}
    for key, source in sources.items():
        if type(key) is not str or not key.strip() or len(key) > 128 or key.startswith("binding:"):
            raise InspectionError("Observed aliases must be bounded non-binding names")
        result[key] = _source(source, identity=identity)
    return result


class DOMInspector:
    def __init__(self, browser, identity_sources=None):
        self.browser = browser
        self.identity_sources = (
            None if identity_sources is None else _sources(identity_sources, identity=True)
        )
        self.last_capture_identity: CaptureIdentity | None = None

    def __call__(self, checkpoint, context, sequence=None) -> dict:
        self.last_capture_identity = None
        if type(checkpoint) is not dict or type(context) is not dict:
            raise InspectionError("Checkpoint and context must be objects")
        observe = checkpoint.get("observe", {})
        if type(observe) is not dict or set(observe) - {"facts", "identity"}:
            raise InspectionError("Checkpoint observe contains unsupported fields")
        facts_sources = _sources(observe.get("facts", {}))
        known_identity = (
            context.get("identity") is not None or checkpoint.get("identity_required") is True
        )
        # Before creation, a previous conversation may still be active in the
        # sidebar. Defaults must not bind that old object to a new creation route.
        identity_sources = self.identity_sources if known_identity else None
        if "identity" in observe:
            identity_sources = _sources(observe["identity"], identity=True)
        errors, facts = {}, {}
        checks = checkpoint.get("checks", [])
        if type(checks) is not list or any(type(item) is not dict for item in checks):
            raise InspectionError("Checkpoint checks must be a list of objects")
        bindings = context.get("bindings", {})
        if type(bindings) is not dict:
            raise InspectionError("Context bindings must be an object")
        # Only explicit expected references can expose captured historical names.
        # A stale binding is never substituted for a missing actual observation.
        actual_binding_names = {
            check.get("actual")
            for check in checks
            if isinstance(check.get("actual"), str) and check["actual"].startswith("binding:")
        }
        for name in actual_binding_names:
            errors["facts." + name] = "binding_is_not_fresh_actual"
        for check in checks:
            reference = check.get("expected_ref")
            if (
                isinstance(reference, str)
                and reference.startswith("binding:")
                and reference not in actual_binding_names
            ):
                key = reference[len("binding:") :]
                if key in bindings:
                    _json(bindings[key])
                    if len(json.dumps(bindings[key], ensure_ascii=False)) > 16000:
                        errors["facts." + reference] = "binding_size_limit"
                    else:
                        facts[reference] = copy.deepcopy(bindings[key])
        if known_identity and identity_sources is None:
            errors["identity"] = "identity_sources_missing"
        for check in checks:
            actual = check.get("actual")
            if (
                isinstance(actual, str)
                and actual not in facts_sources
                and actual not in actual_binding_names
            ):
                errors["facts." + actual] = "source_missing"
        if not facts_sources and identity_sources is None:
            return {"facts": facts, "identity": None, "observation_errors": errors}
        args = {"facts": facts_sources, "identity": identity_sources or {}}
        try:
            serialized = json.dumps(args, ensure_ascii=False, allow_nan=False)
            response = self.browser.call(
                "Runtime.evaluate",
                expression=f"({INSPECT_EXPRESSION})(JSON.parse({json.dumps(serialized, ensure_ascii=False)}))",
                returnByValue=True,
                _response_timeout=2,
            )
            if not isinstance(response, dict) or response.get("exceptionDetails"):
                raise InspectionError("Atomic observation did not finish")
            observed = response.get("result", {}).get("value")
            if type(observed) is not dict or any(
                type(observed.get(key)) is not dict for key in ("facts", "identity", "errors")
            ):
                raise InspectionError("Atomic observation returned invalid data")
            _json(observed)
        except Exception as error:
            errors["observation"] = "read_unavailable:" + type(error).__name__
            return {"facts": facts, "identity": None, "observation_errors": errors}
        # Consume configured fields only. An unrelated response key can never
        # become an actual fact or carry the previous context's planned identity.
        for key, value in observed["facts"].items():
            if key not in facts_sources:
                continue
            source = facts_sources[key]
            if source.get("count"):
                valid = type(value) is int and value >= 0
            elif source.get("attribute", "text") in {"checked", "selected"}:
                valid = type(value) is bool
            else:
                valid = type(value) is str and len(value) <= 16000
            if valid:
                facts[key] = value
            else:
                errors["facts." + key] = "fact_type_not_observed"
        errors.update({str(key): str(value) for key, value in observed["errors"].items()})
        for key in facts_sources:
            if key not in facts:
                errors.setdefault("facts." + key, "fact_not_observed")
        try:
            state_text, epoch, url = (
                observed["state_text"],
                observed["document_key"],
                observed["url"],
            )
            if type(state_text) is not str or type(epoch) is not str or type(url) is not str:
                raise InspectionError("Capture identity was not observable")
            self.last_capture_identity = CaptureIdentity(
                url,
                epoch,
                state_key=hashlib.sha256(state_text.encode()).hexdigest(),
            )
        except (KeyError, ValueError, TypeError):
            errors["capture_identity"] = "capture_identity_not_observed"
        actual_identity = observed["identity"]
        identity = None
        if identity_sources is not None:
            observed_identity = {key: actual_identity.get(key) for key in identity_sources}
            if (
                all(type(value) is str and value.strip() for value in observed_identity.values())
                and self.last_capture_identity is not None
            ):
                identity = {**observed_identity, "url": observed["url"]}
            else:
                errors.setdefault("identity", "identity_not_observed")
        return {"facts": facts, "identity": identity, "observation_errors": errors}
