"""读取用例与 Action 目录，展开带输入和检查点的业务工作流。"""

import json
import math
import re
from copy import deepcopy
from html.parser import HTMLParser
from pathlib import Path

from .sequence import SequenceError, validate_steps
from .workflow import WorkflowError, partition_cases, validate_workflow

_TOKEN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_PARAMETER_FIELDS = {"text", "value", "title", "name", "url", "url_prefix"}


class CatalogError(ValueError):
    """Input cannot be imported or prepared without explicit missing information."""


def _string(value, label):
    if type(value) is not str or not value.strip():
        raise CatalogError(f"{label} must be a nonempty string")


def _json(value):
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise CatalogError("Catalog data must contain finite JSON values") from error


class _WorkbenchData(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.active = False
        self.blocks, self.parts = [], []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "script" and dict(attrs).get("id") == "workbench-data":
            if self.active:
                raise CatalogError("Nested workbench data blocks")
            self.active, self.parts = True, []

    def handle_data(self, data):
        if self.active:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "script" and self.active:
            self.blocks.append("".join(self.parts))
            self.active = False


def _normalize_case(raw, *, version=None, source=None):
    if type(raw) is not dict:
        raise CatalogError("Case must be an object")
    identifier = raw.get("id")
    _string(identifier, "Case id")
    _string(raw.get("title"), "Case title")
    normalized = deepcopy(raw)
    for key in ("steps", "expected"):
        value = raw.get(key, [])
        if type(value) is str:
            value = [value] if value else []
        if type(value) is not list or any(type(item) is not str for item in value):
            raise CatalogError(f"Case {key} must be strings or a list of strings")
        normalized[key] = deepcopy(value)
    normalized["version"] = raw.get("version", version)
    normalized["result"] = deepcopy(raw.get("result", ""))
    normalized["note"] = deepcopy(raw.get("note", ""))
    normalized["source"] = source
    normalized["raw"] = deepcopy(raw)
    normalized["embedded_checks"] = deepcopy(
        raw.get(
            "embedded_checks",
            [step for step in normalized["steps"] if re.search(r"检查|核对|验证", step)],
        )
    )
    _json(normalized)
    return normalized


def expectation_requirements(case):
    """Expose original and inline checks without interpreting their truth.

    Existing expected-result indices stay unchanged. Additional inline checks
    need embedded:<index> coverage when a separate expected list also exists.
    Only exact duplicate text is coalesced; paraphrases remain separate.
    """
    expected = case.get("expected") or []
    embedded = case.get(
        "embedded_checks",
        [step for step in case.get("steps", []) if re.search(r"检查|核对|验证", step)],
    )
    if any(
        type(values) is not list
        or any(type(value) is not str or not value.strip() for value in values)
        for values in (expected, embedded)
    ):
        raise CatalogError("Expected results and embedded checks must be nonempty strings")
    if not expected:
        return [
            {"key": str(index), "source": "embedded_check", "text": text}
            for index, text in enumerate(embedded)
        ]
    requirements = [
        {"key": str(index), "source": "expected", "text": text}
        for index, text in enumerate(expected)
    ]
    for index, text in enumerate(embedded):
        if text not in expected:
            requirements.append(
                {"key": "embedded:" + str(index), "source": "embedded_check", "text": text}
            )
    return requirements


def _markdown_cases(text):
    header = re.compile(r"^#{1,3}\s+([^\s]+)\s+(.+?)\s*$", re.M)
    found = []
    for match in header.finditer(text):
        identifier = match.group(1)
        if re.search(r"\d", identifier) and re.search(r"[A-Za-z\u4e00-\u9fff]", identifier):
            found.append(match)
    if not found:
        raise CatalogError("Markdown requires case headings such as # TC-001 标题")
    cases = []
    for i, match in enumerate(found):
        end = found[i + 1].start() if i + 1 < len(found) else len(text)
        raw_text = text[match.start() : end]
        case = {
            "id": match.group(1),
            "title": match.group(2),
            "steps": [],
            "expected": [],
            "result": "",
            "note": "",
            "raw_text": raw_text,
        }
        section, target = "steps", None
        for line in text[match.end() : end].splitlines():
            heading = re.match(
                r"^\s*(?:#{1,6}\s*|\*\*)?(操作步骤|执行步骤|步骤|预期结果|预期|结果|备注|版本)",
                line,
            )
            if heading:
                label = heading.group(1)
                if label in {"操作步骤", "执行步骤", "步骤"}:
                    section, target = "steps", None
                elif label in {"预期结果", "预期"}:
                    section, target = "expected", None
                elif label in {"结果", "备注", "版本"}:
                    key = {"结果": "result", "备注": "note", "版本": "version"}[label]
                    value = re.sub(r"^\s*[*#]*\s*" + label + r"\s*[*:：]*\s*", "", line)
                    if value:
                        case[key] = value
                    section, target = key, None
                continue
            numbered = re.match(r"^\s*\d+[.)、]\s+(.+)$", line)
            bullet = re.match(r"^\s*[-*]\s+(.+)$", line) if section == "expected" else None
            if section in {"steps", "expected"} and (numbered or bullet):
                case[section].append((numbered or bullet).group(1))
                target = len(case[section]) - 1
            elif section in {"steps", "expected"} and target is not None:
                case[section][target] += "\n" + line
            elif section in {"result", "note", "version"} and line.strip():
                case[section] = (
                    str(case.get(section, "")) + ("\n" if case.get(section) else "") + line
                )
        for key in ("steps", "expected"):
            case[key] = [value.rstrip() for value in case[key]]
        cases.append(case)
    return cases


class CaseCatalog:
    """Import and select real case IDs, preserving existing result and notes."""

    def __init__(self, cases, *, version=None, source=None, metadata=None):
        if type(cases) is not list or not cases:
            raise CatalogError("Case catalog requires a nonempty case list")
        self.source, self.metadata = source, deepcopy(metadata or {})
        self._cases = {}
        for raw in cases:
            case = _normalize_case(raw, version=version, source=source)
            if case["id"] in self._cases:
                raise CatalogError("Duplicate real case id")
            self._cases[case["id"]] = case

    @classmethod
    def from_file(cls, path):
        path = Path(path)
        text = path.read_text(encoding="utf-8-sig")
        suffix = path.suffix.lower()
        if suffix in {".md", ".markdown", ".txt"}:
            return cls(_markdown_cases(text), source=str(path.resolve()))
        if suffix in {".html", ".htm"}:
            parser = _WorkbenchData()
            parser.feed(text)
            if len(parser.blocks) != 1 or parser.active:
                raise CatalogError("HTML must contain exactly one complete script#workbench-data")
            payload = json.loads(parser.blocks[0])
        elif suffix == ".json":
            payload = json.loads(text)
        else:
            raise CatalogError("Supported imports are Markdown, HTML workbench, and JSON")
        if type(payload) is list:
            return cls(payload, source=str(path.resolve()))
        if type(payload) is not dict or type(payload.get("cases")) is not list:
            raise CatalogError("JSON backup must contain cases")
        metadata = {
            key: deepcopy(value)
            for key, value in payload.items()
            if key in {"id", "title", "version", "revision", "schemaVersion"}
        }
        return cls(
            payload["cases"],
            version=payload.get("version", payload.get("revision")),
            source=str(path.resolve()),
            metadata=metadata,
        )

    def get(self, case_id):
        _string(case_id, "Requested case id")
        if case_id not in self._cases:
            raise CatalogError(f"Unknown exact case id: {case_id}")
        return deepcopy(self._cases[case_id])

    def select(self, case_ids):
        if type(case_ids) is not list or len(case_ids) != len(set(case_ids)):
            raise CatalogError("Select a list of unique exact case ids")
        return [self.get(case_id) for case_id in case_ids]

    @property
    def ids(self):
        return list(self._cases)


def _capture_map(steps):
    return {step["capture"]["as"] for step in steps if step.get("capture")}


def _validate_action_steps(steps, imports=()):
    preceding = [
        {
            "id": f"__import_{i}",
            "op": "click",
            "target": {"scope": "body", "name": "Import validation"},
            "capture": {"as": binding, "selector": "body"},
            "after": {"url": "https://validation.invalid/"},
        }
        for i, binding in enumerate(imports)
    ]
    try:
        preliminary = deepcopy(steps)
        for step in preliminary:
            if (
                step.get("op") == "calendar"
                and type(step.get("title")) is str
                and _TOKEN.search(step["title"])
            ):
                step["title"] = "2026-01-01"
        validate_steps(preceding + preliminary)
    except (SequenceError, TypeError) as error:
        raise CatalogError(str(error)) from error


class ActionCatalog:
    """Validated action templates. Substitutions are data, never executable code."""

    def __init__(self, data):
        if (
            type(data) is not dict
            or type(data.get("version")) is not int
            or data["version"] != 1
            or set(data) - {"version", "actions"}
        ):
            raise CatalogError("Action catalog version must be 1")
        if type(data.get("actions")) is not list or not data["actions"]:
            raise CatalogError("Action catalog requires actions")
        self._actions = {}
        for action in data["actions"]:
            if type(action) is not dict or set(action) - {
                "id",
                "description",
                "params",
                "imports",
                "steps",
            }:
                raise CatalogError("Action contains unsupported fields")
            _string(action.get("id"), "Action id")
            if action["id"] in self._actions:
                raise CatalogError("Action ids must be unique")
            imports = action.get("imports", [])
            if (
                type(imports) is not list
                or any(type(item) is not str or not item for item in imports)
                or len(imports) != len(set(imports))
            ):
                raise CatalogError("Action imports must name unique prior captures")
            params = action.get("params", {})
            if type(params) is not dict:
                raise CatalogError("Action parameter schema must be an object")
            for name, spec in params.items():
                if (
                    not _TOKEN.fullmatch("${" + name + "}")
                    or type(spec) is not dict
                    or set(spec) - {"type", "default", "required"}
                ):
                    raise CatalogError("Action parameter schema is invalid")
                if spec.get("type", "string") not in {"string", "number", "integer", "boolean"}:
                    raise CatalogError("Unsupported action parameter type")
                if type(spec.get("required", True)) is not bool:
                    raise CatalogError("Parameter required must be boolean")
            if type(action.get("steps")) is not list or not action["steps"]:
                raise CatalogError("Action requires explicit steps")
            _validate_action_steps(action["steps"], imports)
            placeholders = set()

            def tokens(value, key=None):
                if type(value) is dict:
                    for k, item in value.items():
                        tokens(item, k)
                elif type(value) is list:
                    for item in value:
                        tokens(item, key)
                elif type(value) is str:
                    names = set(_TOKEN.findall(value))
                    if names and key not in _PARAMETER_FIELDS:
                        raise CatalogError(
                            "Parameters may only replace data, never selectors or operation structure"
                        )
                    placeholders.update(names)

            tokens(action["steps"])
            if placeholders - params.keys():
                raise CatalogError("Every action placeholder requires a parameter declaration")
            if _capture_map(action["steps"]).intersection(imports):
                raise CatalogError("An action may not overwrite an imported capture")
            self._actions[action["id"]] = deepcopy(action)
        _json(data)

    @classmethod
    def from_file(cls, path):
        return cls(json.loads(Path(path).read_text(encoding="utf-8-sig")))

    def get(self, action_id):
        if action_id not in self._actions:
            raise CatalogError(f"Unknown cached action: {action_id}")
        return deepcopy(self._actions[action_id])

    def expand(self, action_id, params=None, *, namespace, bindings=None):
        _string(namespace, "Action instance namespace")
        action, params, bindings = self.get(action_id), params or {}, bindings or {}
        if type(params) is not dict or set(params) - action.get("params", {}).keys():
            raise CatalogError("Action received unknown or malformed parameters")
        if type(bindings) is not dict or set(bindings) != set(action.get("imports", [])):
            raise CatalogError("Action imports require explicit preceding capture bindings")
        for binding in bindings.values():
            _string(binding, "Capture import")
        values = {}
        for name, spec in action.get("params", {}).items():
            if name not in params and "default" not in spec:
                raise CatalogError(f"Missing explicit action parameter: {name}")
            value = params.get(name, spec.get("default"))
            kind = spec.get("type", "string")
            matches = {
                "string": type(value) is str,
                "number": type(value) in {int, float},
                "integer": type(value) is int,
                "boolean": type(value) is bool,
            }[kind]
            if not matches or type(value) is float and not math.isfinite(value):
                raise CatalogError(f"Action parameter {name} has incorrect type")
            values[name] = value
        captures = {name: namespace + "::" + name for name in _capture_map(action["steps"])}
        names = {**bindings, **captures}

        def substitute(value, key=None):
            if type(value) is dict:
                return {k: substitute(item, k) for k, item in value.items()}
            if type(value) is list:
                return [substitute(item, key) for item in value]
            if type(value) is str:
                if key in {"ref", "saved", "as"}:
                    if value not in names:
                        raise CatalogError("Action contains an undeclared capture reference")
                    return names[value]
                return _TOKEN.sub(lambda match: str(values[match.group(1)]), value)
            return value

        steps = substitute(action["steps"])
        for step in steps:
            step["id"] = namespace + "::" + step["id"]
        _validate_action_steps(steps, bindings.values())
        return steps


def assemble_workflow(cases, mappings, actions):
    """Compose explicit case mappings; missing preparation never becomes a pass.

    Mapping: inputs, route_key, independent, depends_on, prerequisites,
    checkpoints, expectations. Expectations maps each zero-based source expected
    item (or embedded check) to check IDs. Each checkpoint has key, action/params
    (or literal steps), bindings, order, requires, checks, observe, uses.
    Identical checkpoint keys share only if their complete definitions agree.
    """
    if (
        not isinstance(actions, ActionCatalog)
        or type(cases) is not list
        or type(mappings) is not dict
    ):
        raise CatalogError("Supply selected cases, explicit mappings, and an ActionCatalog")
    missing, selected, prepared = [], set(), []
    for case in cases:
        _string(case.get("id"), "Case id")
        if case["id"] in selected:
            raise CatalogError("Selected cases must be unique")
        selected.add(case["id"])
        mapping = mappings.get(case["id"])
        if mapping is None:
            missing.append(
                {"case_id": case["id"], "reason": "No explicit action and expectation mapping"}
            )
            continue
        allowed = {
            "inputs",
            "route_key",
            "independent",
            "depends_on",
            "prerequisites",
            "checkpoints",
            "expectations",
        }
        if type(mapping) is not dict or set(mapping) - allowed:
            raise CatalogError("Case mapping contains unsupported fields")
        expected = expectation_requirements(case)
        coverage = mapping.get("expectations")
        if (
            type(coverage) is not dict
            or set(coverage) != {item["key"] for item in expected}
            or not expected
        ):
            missing.append(
                {
                    "case_id": case["id"],
                    "reason": "Every original expected result and embedded check needs explicit coverage",
                    "required_keys": [item["key"] for item in expected],
                }
            )
            continue
        if any(
            type(ids) is not list or not ids or any(type(key) is not str for key in ids)
            for ids in coverage.values()
        ):
            raise CatalogError("Expectation coverage must list explicit check IDs")
        if type(mapping.get("independent", False)) is not bool:
            raise CatalogError("independent must be a boolean")
        inputs = mapping.get("inputs", {})
        if type(inputs) is not dict:
            raise CatalogError("Mapped inputs must be an object")
        prepared.append(
            {
                "case": case,
                "mapping": mapping,
                "id": case["id"],
                "inputs": inputs,
                "requires": list(dict.fromkeys(key for ids in coverage.values() for key in ids)),
            }
        )
    if missing:
        return {
            "status": "preparation_required",
            "missing": missing,
            "selected_ids": [case["id"] for case in cases],
        }
    buckets = {}
    for item in prepared:
        mapping = item["mapping"]
        route_key = mapping.get("route_key", "default")
        _string(route_key, "Route compatibility key")
        if mapping.get("independent"):
            route_key += "::independent::" + item["id"]
        buckets.setdefault(route_key, []).append(item)
    groups = []
    for key, bucket in buckets.items():
        for group in partition_cases(
            [{"id": item["id"], "inputs": item["inputs"]} for item in bucket]
        ):
            group["key"], group["items"] = (
                key,
                [item for item in bucket if item["id"] in group["cases"]],
            )
            groups.append(group)
    plan = {"version": 1, "budget": {}, "cases": [], "routes": []}
    for route_index, group in enumerate(groups):
        route_id = f"route_{route_index + 1}"
        route = {
            "id": route_id,
            "cases": group["cases"],
            "inputs": group["inputs"],
            "budget": {},
            "checkpoints": [],
        }
        checkpoint_map = {}
        for item in group["items"]:
            mapping = item["mapping"]
            plan["cases"].append(
                {
                    "id": item["id"],
                    "requires": item["requires"],
                    "inputs": item["inputs"],
                    "depends_on": mapping.get("depends_on", []),
                }
            )
            phases = mapping.get("prerequisites", []) + mapping.get("checkpoints", [])
            if not phases:
                raise CatalogError("Mapped case requires explicit checkpoints")
            for definition in phases:
                allowed = {
                    "key",
                    "order",
                    "action",
                    "params",
                    "bindings",
                    "steps",
                    "requires",
                    "checks",
                    "observe",
                    "uses",
                    "identity_required",
                }
                if type(definition) is not dict or set(definition) - allowed:
                    raise CatalogError("Checkpoint mapping contains unsupported fields")
                _string(definition.get("key"), "Shared checkpoint key")
                key = definition["key"]
                if type(definition.get("order", 0)) is not int:
                    raise CatalogError("Checkpoint order must be integer")
                if key in checkpoint_map:
                    original = checkpoint_map[key]
                    executable_keys = allowed - {"checks", "observe", "requires"}
                    if any(
                        original.get(field) != definition.get(field) for field in executable_keys
                    ):
                        raise CatalogError(
                            "Shared checkpoint parameters or expected results conflict"
                        )
                    checks = {check["id"]: check for check in original.get("checks", [])}
                    for check in definition.get("checks", []):
                        if check["id"] in checks and checks[check["id"]] != check:
                            raise CatalogError("Shared check ID has conflicting expected results")
                        checks[check["id"]] = deepcopy(check)
                    original["checks"] = list(checks.values())
                    original["requires"] = list(
                        dict.fromkeys(original.get("requires", []) + definition.get("requires", []))
                    )
                    if "observe" in definition:
                        observed = original.setdefault("observe", {})
                        for section, sources in definition["observe"].items():
                            reads = observed.setdefault(section, {})
                            for fact, source in sources.items():
                                if fact in reads and reads[fact] != source:
                                    raise CatalogError(
                                        "Shared observed fact has conflicting DOM sources"
                                    )
                                reads[fact] = deepcopy(source)
                else:
                    checkpoint_map[key] = deepcopy(definition)
        captures = {}
        check_names = {}
        for definition in checkpoint_map.values():
            for check in definition.get("checks", []):
                if check.get("id") in check_names:
                    raise CatalogError("Prepared check ID belongs to multiple checkpoints")
                check_names[check.get("id")] = route_id + "::" + check.get("id", "")
        for definition in sorted(checkpoint_map.values(), key=lambda value: value.get("order", 0)):
            namespace = route_id + "::" + definition["key"]
            if "action" in definition and "steps" in definition:
                raise CatalogError("Choose cached action or literal steps, not both")
            if "action" in definition:
                imported = {}
                for name, source in definition.get("bindings", {}).items():
                    if source not in captures:
                        raise CatalogError(
                            "Action import must reference a preceding checkpoint capture"
                        )
                    imported[name] = captures[source]
                steps = actions.expand(
                    definition["action"],
                    definition.get("params", {}),
                    namespace=namespace,
                    bindings=imported,
                )
                original = actions.get(definition["action"])
                for capture in _capture_map(original["steps"]):
                    captures[definition["key"] + "::" + capture] = namespace + "::" + capture
            else:
                if definition.get("params") or definition.get("bindings"):
                    raise CatalogError("Parameters and bindings require a cached action")
                steps = deepcopy(definition.get("steps", []))
                for step in steps:
                    step["id"] = namespace + "::" + step["id"]
            checks = deepcopy(definition.get("checks", []))
            for check in checks:
                check["id"] = check_names[check["id"]]
            requirements = definition.get("requires", [])
            if any(key not in check_names for key in requirements):
                raise CatalogError("Checkpoint prerequisite references unknown check")
            cp = {
                "id": namespace,
                "steps": steps,
                "checks": checks,
                "requires": [check_names[key] for key in requirements],
                "uses": deepcopy(definition.get("uses", {})),
                "identity_required": definition.get("identity_required", False),
            }
            if "observe" in definition:
                cp["observe"] = deepcopy(definition["observe"])
            route["checkpoints"].append(cp)
            for operation, amount in cp["uses"].items():
                route["budget"][operation] = route["budget"].get(operation, 0) + amount
                plan["budget"][operation] = plan["budget"].get(operation, 0) + amount
        for case in plan["cases"]:
            if case["id"] in route["cases"]:
                if any(key not in check_names for key in case["requires"]):
                    raise CatalogError("Expected result mapped to an absent check")
                case["requires"] = [check_names[key] for key in case["requires"]]
        plan["routes"].append(route)
    try:
        validated = validate_workflow(plan)
    except WorkflowError as error:
        raise CatalogError(str(error)) from error
    return {
        "status": "ready",
        "workflow": validated,
        "missing": [],
        "source_cases": [
            {
                "id": case["id"],
                "version": case.get("version"),
                "title": case["title"],
                "steps": deepcopy(case.get("steps", [])),
                "expected": deepcopy(case.get("expected", [])),
                "result": deepcopy(case.get("result", "")),
                "note": deepcopy(case.get("note", "")),
            }
            for case in cases
        ],
    }
