"""按用例依赖和对象身份执行已编排流程，保留逐步状态及独立预期。"""

import hashlib
import json
import math
import time
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

from .sequence import SequenceError, SequenceRunner, validate_steps

STATUSES = {"PASS", "FAIL", "BLOCKED", "REVIEW"}
_MUTATIONS = {
    "click",
    "fill",
    "select",
    "key",
    "calendar",
    "calendar_navigate",
    "reveal",
    "reset_scroll",
}


class WorkflowError(ValueError):
    """The supplied workflow cannot be safely planned or executed."""


class ObjectIdentityError(WorkflowError):
    """Current page can no longer be associated with the intended object."""


def _text(value, label):
    if type(value) is not str or not value.strip():
        raise WorkflowError(f"{label} must be a nonempty string")


def _object(value, keys, label):
    if type(value) is not dict or set(value) - keys:
        raise WorkflowError(f"{label} must be an object containing supported keys")


def _json(value):
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise WorkflowError("Workflow values must be finite JSON data") from error


def _identifiers(value, label):
    if (
        type(value) is not list
        or any(type(item) is not str for item in value)
        or len(value) != len(set(value))
    ):
        raise WorkflowError(f"{label} must be a list of unique identifiers")
    for item in value:
        _text(item, label)


def _counts(value, label):
    if type(value) is not dict:
        raise WorkflowError(f"{label} must be an object")
    for key, count in value.items():
        _text(key, label)
        if type(count) is not int or count < 0:
            raise WorkflowError(f"{label} counts must be nonnegative integers")


def _identity(value):
    _object(value, {"name", "platform", "url", "object_id"}, "Identity")
    if not {"name", "platform", "url"} <= set(value):
        raise WorkflowError("Identity requires scheme name, platform, and detail URL")
    for key, item in value.items():
        _text(item, f"Identity {key}")
    if not value["url"].startswith(("http://", "https://")):
        raise WorkflowError("Identity URL must be an HTTP or HTTPS detail URL")


def _check(check):
    _object(
        check, {"id", "kind", "actual", "op", "expected", "expected_ref", "description"}, "Check"
    )
    for key in ("id", "actual"):
        _text(check.get(key), f"Check {key}")
    if check["actual"].startswith("binding:"):
        raise WorkflowError("A captured expected binding cannot replace a fresh actual observation")
    kind = check.get("kind", "exact")
    if kind not in {"exact", "semantic"}:
        raise WorkflowError("Check kind must be exact or semantic")
    if "description" in check:
        _text(check["description"], "Check description")
    if "expected" in check and "expected_ref" in check:
        raise WorkflowError("Choose expected or expected_ref, not both")
    if "expected_ref" in check:
        _text(check["expected_ref"], "Expected fact reference")
    if kind == "semantic":
        _text(check.get("expected"), "Semantic expected result")
        if "op" in check or "expected_ref" in check:
            raise WorkflowError("Semantic checks take literal expected text only")
    else:
        op = check.get("op", "eq")
        if op not in {"eq", "ne", "gt", "ge", "lt", "le", "contains", "present"}:
            raise WorkflowError("Unsupported exact comparison")
        if op == "present":
            if "expected" in check or "expected_ref" in check:
                raise WorkflowError("present does not accept expected values")
        elif "expected" not in check and "expected_ref" not in check:
            raise WorkflowError("Exact comparison requires expected or expected_ref")
    _json(check)


def _observations(value):
    """Validate declarative DOM reads, never browser commands or code."""
    _object(value, {"facts", "identity"}, "Checkpoint observe")
    for section in ("facts", "identity"):
        if section not in value:
            continue
        sources = value.get(section, {})
        if type(sources) is not dict:
            raise WorkflowError("Observed sources must be an object")
        if section == "identity" and (
            set(sources) - {"name", "platform", "object_id"}
            or not {"name", "platform"} <= sources.keys()
        ):
            raise WorkflowError("Observed identity requires page-derived name and platform")
        for key, source in sources.items():
            _text(key, "Observed fact name")
            _object(
                source,
                {"scope", "selector", "attribute", "count", "index", "map_values", "name", "match"},
                "Observed DOM source",
            )
            for selector in ("scope", "selector"):
                _text(source.get(selector), f"Observed {selector}")
            if "name" in source:
                _text(source["name"], "Observed control name")
            if "match" in source and (
                "name" not in source or source["match"] not in {"exact", "contains"}
            ):
                raise WorkflowError("Observed name match requires a name and exact or contains")
            if source.get("attribute", "text") not in {
                "text",
                "own_text",
                "name",
                "value",
                "checked",
                "selected",
                "alt",
                "title",
            }:
                raise WorkflowError("Observed attribute is not supported")
            if "map_values" in source:
                mapping = source["map_values"]
                if (
                    not isinstance(mapping, dict)
                    or not mapping
                    or any(
                        not isinstance(key, str) or not isinstance(item, str)
                        for key, item in mapping.items()
                    )
                ):
                    raise WorkflowError("Observed value mapping must contain literal string pairs")
            if type(source.get("count", False)) is not bool:
                raise WorkflowError("Observed count must be a boolean")
            if "index" in source and (type(source["index"]) is not int or source["index"] < 0):
                raise WorkflowError("Observed index must be a nonnegative integer")
            if source.get("count") and ("index" in source or "attribute" in source):
                raise WorkflowError("Count observation cannot also select an index or attribute")
            if section == "identity" and (
                source.get("count") or source.get("attribute", "text") in {"checked", "selected"}
            ):
                raise WorkflowError("Identity must read actual text or value from the page")
    _json(value)


def validate_workflow(plan):
    """Validate all routes, references, coverage, and exclusive input before input."""
    _object(plan, {"version", "cases", "routes", "budget"}, "Workflow")
    if type(plan.get("version")) is not int or plan["version"] != 1:
        raise WorkflowError("Workflow version must be 1")
    _counts(plan.get("budget", {}), "Workflow budget")
    cases, routes = plan.get("cases"), plan.get("routes")
    if type(cases) is not list or not cases or type(routes) is not list or not routes:
        raise WorkflowError("Workflow requires nonempty cases and routes")
    case_map, all_checks, assignments, route_ids = {}, set(), {}, set()
    for case in cases:
        _object(case, {"id", "requires", "inputs", "depends_on", "description"}, "Case")
        _text(case.get("id"), "Case id")
        if case["id"] in case_map:
            raise WorkflowError("Case ids must be unique")
        _identifiers(case.get("requires"), "Case required checks")
        if not case["requires"]:
            raise WorkflowError("Every case requires at least one explicit check")
        _identifiers(case.get("depends_on", []), "Case dependencies")
        if type(case.get("inputs", {})) is not dict:
            raise WorkflowError("Case inputs must be an object")
        case_map[case["id"]] = case
    for route in routes:
        _object(route, {"id", "cases", "inputs", "identity", "budget", "checkpoints"}, "Route")
        _text(route.get("id"), "Route id")
        if route["id"] in route_ids:
            raise WorkflowError("Route ids must be unique")
        route_ids.add(route["id"])
        _identifiers(route.get("cases"), "Route case ids")
        if not route["cases"] or not set(route["cases"]) <= case_map.keys():
            raise WorkflowError("Route must reference existing cases")
        inputs = route.get("inputs", {})
        if type(inputs) is not dict:
            raise WorkflowError("Route inputs must be an object")
        for case_id in route["cases"]:
            if case_id in assignments:
                raise WorkflowError("A case may belong to exactly one route")
            assignments[case_id] = route["id"]
            for key, value in case_map[case_id].get("inputs", {}).items():
                if key not in inputs or not _equal(inputs[key], value):
                    raise WorkflowError(
                        "Conflicting or missing case inputs require separate routes"
                    )
        _counts(route.get("budget", {}), "Route budget")
        if "identity" in route:
            _identity(route["identity"])
        checkpoints = route.get("checkpoints")
        if type(checkpoints) is not list or not checkpoints:
            raise WorkflowError("Route requires checkpoints")
        known, checkpoint_ids, steps = set(), set(), []
        uses = {}
        for cp in checkpoints:
            _object(
                cp,
                {"id", "steps", "uses", "requires", "checks", "identity_required", "observe"},
                "Checkpoint",
            )
            _text(cp.get("id"), "Checkpoint id")
            if cp["id"] in checkpoint_ids:
                raise WorkflowError("Checkpoint ids must be unique within a route")
            checkpoint_ids.add(cp["id"])
            _identifiers(cp.get("requires", []), "Checkpoint dependencies")
            if not set(cp.get("requires", [])) <= known:
                raise WorkflowError(
                    "Checkpoint dependencies must name preceding checks in its route"
                )
            if type(cp.get("identity_required", False)) is not bool:
                raise WorkflowError("identity_required must be a boolean")
            if "observe" in cp:
                _observations(cp["observe"])
            _counts(cp.get("uses", {}), "Checkpoint uses")
            for key, count in cp.get("uses", {}).items():
                uses[key] = uses.get(key, 0) + count
            if type(cp.get("steps", [])) is not list:
                raise WorkflowError("Checkpoint steps must be a list")
            steps.extend(cp.get("steps", []))
            if type(cp.get("checks", [])) is not list:
                raise WorkflowError("Checkpoint checks must be a list")
            if not cp.get("steps") and not cp.get("checks"):
                raise WorkflowError("Checkpoint needs steps or checks")
            for check in cp.get("checks", []):
                _check(check)
                if check["id"] in all_checks:
                    raise WorkflowError("Check ids must be globally unique")
                all_checks.add(check["id"])
                known.add(check["id"])
        if steps:
            try:
                validate_steps(steps)
            except (SequenceError, TypeError) as error:
                raise WorkflowError(str(error)) from error
        for case_id in route["cases"]:
            if not set(case_map[case_id]["requires"]) <= known:
                raise WorkflowError("Case requires checks absent from its assigned route")
        for key, count in uses.items():
            if count > route.get("budget", {}).get(key, 0):
                raise WorkflowError("Planned uses exceed route budget")
    if assignments.keys() != case_map.keys():
        raise WorkflowError("Every case must be assigned to one route")
    total = {}
    for route in routes:
        for cp in route["checkpoints"]:
            for key, count in cp.get("uses", {}).items():
                total[key] = total.get(key, 0) + count
    for key, count in total.items():
        if count > plan.get("budget", {}).get(key, 0):
            raise WorkflowError("Planned uses exceed workflow budget")
    # Dependencies may be within one route or in an earlier route. Cycle and
    # forward-route rejection prevents relying on a case that will run later.
    route_order = {route["id"]: i for i, route in enumerate(routes)}
    visiting, visited = set(), set()

    def visit(case_id):
        if case_id in visiting:
            raise WorkflowError("Case dependencies contain a cycle")
        if case_id in visited:
            return
        visiting.add(case_id)
        for dep in case_map[case_id].get("depends_on", []):
            if dep not in case_map or dep == case_id:
                raise WorkflowError("Case dependency must name another existing case")
            if route_order[assignments[dep]] > route_order[assignments[case_id]]:
                raise WorkflowError("Dependent route must follow its prerequisite route")
            visit(dep)
        visiting.remove(case_id)
        visited.add(case_id)

    for case_id in case_map:
        visit(case_id)
    _json(plan)
    return deepcopy(plan)


def _equal(actual, expected):
    if type(actual) is not type(expected):
        return False
    if isinstance(actual, dict):
        return actual.keys() == expected.keys() and all(
            _equal(actual[k], expected[k]) for k in actual
        )
    if isinstance(actual, list):
        return len(actual) == len(expected) and all(
            _equal(a, b) for a, b in zip(actual, expected, strict=True)
        )
    return actual == expected


def evaluate_exact(check, facts):
    """Exact typed facts; missing/unsupported observation remains REVIEW."""
    _check(check)
    key, op = check["actual"], check.get("op", "eq")
    if key not in facts:
        return {"status": "REVIEW", "reason": f"Fact {key} was not observed"}
    actual = facts[key]
    if op == "present":
        return {"status": "PASS", "actual": deepcopy(actual), "reason": "Fact was observed"}
    if "expected_ref" in check:
        if check["expected_ref"] not in facts:
            return {"status": "REVIEW", "reason": "Expected fact reference was not observed"}
        expected = facts[check["expected_ref"]]
    else:
        expected = check["expected"]
    compatible = True
    if op in {"eq", "ne"}:
        matched = _equal(actual, expected)
        if op == "ne":
            matched = not matched
    elif op == "contains":
        compatible = type(actual) is str and type(expected) is str
        matched = compatible and expected in actual
    else:

        def numeric(value):
            return type(value) in {int, float} and math.isfinite(value)

        compatible = numeric(actual) and numeric(expected)
        matched = (
            compatible
            and {
                "gt": lambda: actual > expected,
                "ge": lambda: actual >= expected,
                "lt": lambda: actual < expected,
                "le": lambda: actual <= expected,
            }[op]()
        )
    return {
        "status": ("PASS" if matched else "FAIL") if compatible else "REVIEW",
        "actual": deepcopy(actual),
        "expected": deepcopy(expected),
        "reason": "Exact comparison matched" if matched else "Exact comparison did not match",
    }


def partition_cases(cases):
    """Group compatible input maps; this is preparation, not business execution."""
    groups = []
    for case in cases:
        _text(case.get("id"), "Case id")
        inputs = case.get("inputs", {})
        if type(inputs) is not dict:
            raise WorkflowError("Case inputs must be an object")
        for group in groups:
            if all(
                key not in group["inputs"] or _equal(value, group["inputs"][key])
                for key, value in inputs.items()
            ):
                group["cases"].append(case["id"])
                group["inputs"].update(deepcopy(inputs))
                break
        else:
            groups.append({"cases": [case["id"]], "inputs": deepcopy(inputs)})
    return groups


class WorkflowRunner:
    """Checkpoint batches with durable budgets and per-case coverage results."""

    def __init__(
        self,
        plan,
        *,
        execute,
        journal,
        run_id=None,
        semantic_evaluator=None,
        exact_evaluator=None,
        on_checkpoint=None,
    ):
        self.plan = validate_workflow(plan)
        if not callable(execute):
            raise WorkflowError("execute must be a checkpoint callback")
        for evaluator in (semantic_evaluator, exact_evaluator, on_checkpoint):
            if evaluator is not None and not callable(evaluator):
                raise WorkflowError("Evaluators must be callbacks")
        self.execute = execute
        self.semantic_evaluator, self.exact_evaluator = semantic_evaluator, exact_evaluator
        self.on_checkpoint = on_checkpoint
        self.journal = Path(journal)
        if not self.journal.parent.is_dir() or self.journal.exists() or self.journal.is_symlink():
            raise WorkflowError("New journal requires an existing parent and an unused path")
        self.started, self._resume, self._owned, self._lock_owned = False, False, False, False
        self.lock = self.journal.with_name(self.journal.name + ".lock")
        self.state = {
            "version": 1,
            "run_id": run_id or str(uuid4()),
            "plan_hash": self._hash(),
            "status": "ready",
            "uses": {},
            "checks": {},
            "cases": {},
            "routes": {},
        }
        _text(self.state["run_id"], "Run id")
        for route in self.plan["routes"]:
            self.state["routes"][route["id"]] = {
                "status": "pending",
                "uses": {},
                "bindings": {},
                "facts": {},
                "identity": deepcopy(route.get("identity")),
                "checkpoints": {},
                "expected_url": route.get("identity", {}).get("url"),
            }
        self._refresh_cases()

    def _hash(self):
        return hashlib.sha256(
            json.dumps(self.plan, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()

    @classmethod
    def resume(
        cls,
        plan,
        *,
        execute,
        journal,
        verify,
        semantic_evaluator=None,
        exact_evaluator=None,
        on_checkpoint=None,
    ):
        """Prepare resume; verify callback is read-only, and no mutation is replayed.

        verify(checkpoint=..., context=..., record=...) must explicitly return
        committed=True, verified=True plus fresh facts/identity. Anything else
        leaves the uncertain checkpoint unresolved and its route blocked.
        """
        if not callable(verify):
            raise WorkflowError("Recovery requires a read-only verifier")
        path = Path(journal)
        if path.is_symlink() or not path.is_file():
            raise WorkflowError("Recovery journal must be an existing regular file")
        obj = cls.__new__(cls)
        obj.plan = validate_workflow(plan)
        obj.execute, obj.semantic_evaluator, obj.exact_evaluator = (
            execute,
            semantic_evaluator,
            exact_evaluator,
        )
        obj.on_checkpoint = on_checkpoint
        if not callable(execute):
            raise WorkflowError("execute must be callable")
        for evaluator in (semantic_evaluator, exact_evaluator, on_checkpoint):
            if evaluator is not None and not callable(evaluator):
                raise WorkflowError("Evaluators must be callbacks")
        obj.journal, obj.lock = path, path.with_name(path.name + ".lock")
        obj.started, obj._resume, obj._owned, obj._lock_owned = False, True, False, False
        obj.verify = verify
        obj.state = json.loads(path.read_text(encoding="utf-8"))
        if obj.state.get("version") != 1 or obj.state.get("plan_hash") != obj._hash():
            raise WorkflowError("Recovery journal does not match this exact plan")
        obj._validate_state()
        return obj

    def _validate_state(self):
        _text(self.state.get("run_id"), "Saved run id")
        _counts(self.state.get("uses"), "Saved workflow uses")
        if set(self.state.get("routes", {})) != {r["id"] for r in self.plan["routes"]}:
            raise WorkflowError("Saved route identities do not match the plan")
        totals = {}
        for route in self.plan["routes"]:
            saved = self.state["routes"][route["id"]]
            _counts(saved.get("uses"), "Saved route uses")
            if saved.get("identity") is not None:
                _identity(saved["identity"])
            if type(saved.get("bindings")) is not dict or type(saved.get("facts")) is not dict:
                raise WorkflowError("Saved observations must be objects")
            if type(saved.get("checkpoints")) is not dict:
                raise WorkflowError("Saved checkpoint ledger must be an object")
            allowed = {cp["id"]: cp for cp in route["checkpoints"]}
            for key, record in saved.get("checkpoints", {}).items():
                statuses = {"armed", "verified", "uncertain", "blocked", "review"}
                if key not in allowed or record.get("status") not in statuses:
                    raise WorkflowError("Saved checkpoint state is invalid")
            if "identity" in route and not _equal(route["identity"], saved.get("identity")):
                raise WorkflowError("Saved route identity changed from its declared object")
            charged = {}
            for key, record in saved["checkpoints"].items():
                if record["status"] != "blocked":
                    for operation, amount in allowed[key].get("uses", {}).items():
                        charged[operation] = charged.get(operation, 0) + amount
            if saved["uses"] != charged:
                raise WorkflowError("Persisted operation budgets were lost or changed")
            for key, amount in charged.items():
                totals[key] = totals.get(key, 0) + amount
                if amount > route.get("budget", {}).get(key, 0):
                    raise WorkflowError("Saved route budget exceeded")
        if totals != self.state["uses"]:
            raise WorkflowError("Persisted global operation budgets were lost or changed")
        for key, amount in totals.items():
            if amount > self.plan.get("budget", {}).get(key, 0):
                raise WorkflowError("Saved workflow budget exceeded")
        known = {
            check["id"]: (route["id"], cp["id"])
            for route in self.plan["routes"]
            for cp in route["checkpoints"]
            for check in cp.get("checks", [])
        }
        if type(self.state.get("checks")) is not dict:
            raise WorkflowError("Saved checks must be an object")
        for key, check in self.state["checks"].items():
            if (
                key not in known
                or type(check) is not dict
                or check.get("status") not in STATUSES
                or (check.get("route"), check.get("checkpoint")) != known[key]
            ):
                raise WorkflowError("Saved check result has invalid coverage or identity")
            route_id, checkpoint_id = known[key]
            if checkpoint_id not in self.state["routes"][route_id]["checkpoints"]:
                raise WorkflowError("Saved check was not associated with an executed checkpoint")
        _json(self.state)

    def _save(self):
        if not self._owned:
            return
        temporary = self.journal.with_name(self.journal.name + "." + uuid4().hex + ".tmp")
        try:
            with temporary.open("x", encoding="utf-8") as output:
                json.dump(self.state, output, ensure_ascii=False, indent=2, allow_nan=False)
            temporary.replace(self.journal)
        finally:
            temporary.unlink(missing_ok=True)

    def _claim(self):
        with self.lock.open("x", encoding="utf-8") as output:
            self._lock_owned = True
            output.write(self.state["run_id"])
        if not self._resume:
            with self.journal.open("x", encoding="utf-8") as output:
                self._owned = True
                json.dump(self.state, output, ensure_ascii=False, allow_nan=False)
        else:
            self._owned = True

    def _context(self, route):
        saved = self.state["routes"][route["id"]]
        return deepcopy(
            {
                "run_id": self.state["run_id"],
                "route_id": route["id"],
                "inputs": route.get("inputs", {}),
                "identity": saved["identity"],
                "bindings": saved["bindings"],
                "facts": saved["facts"],
                "uses": saved["uses"],
                "checks": self.state["checks"],
                "expected_url": saved.get("expected_url"),
            }
        )

    def _refresh_cases(self):
        cases = {case["id"]: case for case in self.plan["cases"]}
        visiting = set()

        def result(case_id):
            if case_id in visiting:
                raise WorkflowError("Case dependency cycle")
            visiting.add(case_id)
            case = cases[case_id]
            items = [
                self.state["checks"].get(
                    key, {"status": "BLOCKED", "reason": "Check was not executed"}
                )
                for key in case["requires"]
            ]
            statuses = {item["status"] for item in items}
            dependencies = [result(dep)["status"] for dep in case.get("depends_on", [])]
            if "FAIL" in statuses:
                status = "FAIL"
            elif dependencies and any(item != "PASS" for item in dependencies):
                status = "BLOCKED"
            elif "REVIEW" in statuses:
                status = "REVIEW"
            elif statuses == {"PASS"}:
                status = "PASS"
            else:
                status = "BLOCKED"
            visiting.remove(case_id)
            return {
                "status": status,
                "checks": deepcopy(items),
                "required_checks": case["requires"],
                "covered": sum(key in self.state["checks"] for key in case["requires"]),
                "total": len(case["requires"]),
            }

        self.state["cases"] = {case_id: result(case_id) for case_id in cases}

    def _assert_identity(self, route, outcome):
        saved = self.state["routes"][route["id"]]
        identity = outcome.get("identity")
        if identity is None:
            if saved["identity"] is not None:
                raise ObjectIdentityError(
                    "Known object identity must be re-observed at every checkpoint"
                )
            return
        try:
            _identity(identity)
        except WorkflowError as error:
            raise ObjectIdentityError(str(error)) from error
        if saved["identity"] is not None and not _equal(saved["identity"], identity):
            raise ObjectIdentityError("Checkpoint belongs to a different business object")
        saved["identity"] = deepcopy(identity)
        saved["expected_url"] = identity["url"]

    def _accept(self, route, cp, outcome):
        if type(outcome) is not dict or outcome.get("status") != "complete":
            raise WorkflowError("Checkpoint execution was not confirmed complete")
        self._assert_identity(route, outcome)
        saved = self.state["routes"][route["id"]]
        if outcome.get("expected_url") is not None:
            _text(outcome["expected_url"], "Observed locked URL")
            if (
                saved.get("expected_url") is not None
                and saved["expected_url"] != outcome["expected_url"]
            ):
                raise ObjectIdentityError("Checkpoint changed the locked detail URL")
            saved["expected_url"] = outcome["expected_url"]
        for key in ("facts", "bindings"):
            value = outcome.get(key, {})
            if type(value) is not dict:
                raise WorkflowError(f"Observed {key} must be an object")
            _json(value)
            saved[key].update(deepcopy(value))
        context, fresh = self._context(route), outcome.get("facts", {})
        for check in cp.get("checks", []):
            evaluator = (
                self.exact_evaluator
                if check.get("kind", "exact") == "exact"
                else self.semantic_evaluator
            )
            if check.get("kind", "exact") == "exact" and evaluator is None:
                verdict = evaluate_exact(check, fresh)
            elif evaluator is None:
                verdict = {
                    "status": "REVIEW",
                    "reason": "Semantic judgment is not calibrated/configured",
                }
            else:
                try:
                    verdict = evaluator(
                        check=deepcopy(check), facts=deepcopy(fresh), context=context
                    )
                except Exception as error:
                    verdict = {
                        "status": "REVIEW",
                        "reason": f"Judgment unavailable: {type(error).__name__}",
                    }
            if type(verdict) is not dict or verdict.get("status") not in {"PASS", "FAIL", "REVIEW"}:
                verdict = {"status": "REVIEW", "reason": "Evaluator returned no valid verdict"}
            try:
                _json(verdict)
            except WorkflowError:
                verdict = {
                    "status": "REVIEW",
                    "reason": "Evaluator returned invalid observation data",
                }
            self.state["checks"][check["id"]] = {
                **deepcopy(verdict),
                "checkpoint": cp["id"],
                "route": route["id"],
                "identity": deepcopy(saved["identity"]),
            }
        self._refresh_cases()

    def _blocked(self, route, cp, reason):
        saved = self.state["routes"][route["id"]]
        saved["checkpoints"][cp["id"]] = {"status": "blocked", "reason": reason}
        for check in cp.get("checks", []):
            self.state["checks"][check["id"]] = {
                "status": "BLOCKED",
                "reason": reason,
                "checkpoint": cp["id"],
                "route": route["id"],
            }
        self._refresh_cases()
        self._notify(route, cp, saved["checkpoints"][cp["id"]])
        self._save()

    def _notify(self, route, cp, record):
        """Auxiliary evidence callbacks cannot alter business verdicts.

        The callback owns its bounded screenshot deadline; it must not wait for
        unbounded image processing or report rendering before returning.
        """
        if self.on_checkpoint is None:
            return
        started = time.perf_counter()
        try:
            notified = self.on_checkpoint(
                context=self._context(route),
                checkpoint=deepcopy(cp),
                record=deepcopy(record),
                checks={
                    check["id"]: deepcopy(self.state["checks"].get(check["id"]))
                    for check in cp.get("checks", [])
                },
            )
            if notified is not None:
                _json(notified)
                record["notification"] = deepcopy(notified)
        except Exception as error:
            record["notification_error"] = {"type": type(error).__name__, "message": str(error)}
        finally:
            record["notification_ms"] = round((time.perf_counter() - started) * 1000, 3)

    def _external_dependency_failed(self, route, cp):
        check_ids = {check["id"] for check in cp.get("checks", [])}
        relevant = [
            case
            for case in self.plan["cases"]
            if case["id"] in route["cases"]
            and (not check_ids or check_ids.intersection(case["requires"]))
        ]
        if not relevant:
            return False
        blocked = []
        for case in relevant:
            external = [
                dependency
                for dependency in case.get("depends_on", [])
                if dependency not in route["cases"]
            ]
            blocked.append(
                any(self.state["cases"][dependency]["status"] != "PASS" for dependency in external)
            )
        return all(blocked)

    def _recover(self):
        for route in self.plan["routes"]:
            saved = self.state["routes"][route["id"]]
            for cp in route["checkpoints"]:
                record = saved["checkpoints"].get(cp["id"])
                if not record or record["status"] not in {"armed", "uncertain"}:
                    continue
                try:
                    observed = self.verify(
                        checkpoint=deepcopy(cp),
                        context=self._context(route),
                        record=deepcopy(record),
                    )
                    if (
                        type(observed) is not dict
                        or observed.get("committed") is not True
                        or observed.get("verified") is not True
                    ):
                        raise WorkflowError("Read-only recovery did not prove completed checkpoint")
                    self._accept(route, cp, {**observed, "status": "complete"})
                    record.update(status="verified", recovered=True)
                    self._notify(route, cp, record)
                except Exception as error:
                    record.update(status="uncertain", reason=str(error), recovery_review=True)
                self._save()

    def run(self):
        if self.started:
            raise WorkflowError("A workflow instance runs once; resume from its durable journal")
        self.started = True
        started = time.perf_counter()
        try:
            self._claim()
            self.state["status"] = "running"
            self._save()
            if self._resume:
                self._recover()
            for route in self.plan["routes"]:
                saved = self.state["routes"][route["id"]]
                uncertain = False
                for cp in route["checkpoints"]:
                    prior = saved["checkpoints"].get(cp["id"])
                    if prior and prior["status"] == "blocked" and self._resume:
                        # Blocked checkpoints never called the executor or charged
                        # a budget; re-evaluate their prerequisites after recovery.
                        del saved["checkpoints"][cp["id"]]
                        for check in cp.get("checks", []):
                            self.state["checks"].pop(check["id"], None)
                        prior = None
                    if prior:
                        uncertain |= prior["status"] in {"armed", "uncertain"}
                        continue
                    blocked = [
                        key
                        for key in cp.get("requires", [])
                        if self.state["checks"].get(key, {}).get("status") != "PASS"
                    ]
                    if self._external_dependency_failed(route, cp):
                        self._blocked(
                            route, cp, "Prerequisite case from another route did not pass"
                        )
                        continue
                    if uncertain or blocked:
                        self._blocked(
                            route,
                            cp,
                            "Unresolved previous input"
                            if uncertain
                            else "Required checks not passed: " + ", ".join(blocked),
                        )
                        continue
                    if cp.get("identity_required") and saved["identity"] is None:
                        self._blocked(route, cp, "Business object identity was not confirmed")
                        continue
                    if any(
                        saved["uses"].get(key, 0) + amount > route.get("budget", {}).get(key, 0)
                        or self.state["uses"].get(key, 0) + amount
                        > self.plan.get("budget", {}).get(key, 0)
                        for key, amount in cp.get("uses", {}).items()
                    ):
                        self._blocked(route, cp, "Operation budget exhausted")
                        continue
                    # Persist the conservative reservation before invoking any browser callback.
                    for key, amount in cp.get("uses", {}).items():
                        saved["uses"][key] = saved["uses"].get(key, 0) + amount
                        self.state["uses"][key] = self.state["uses"].get(key, 0) + amount
                    record = {"status": "armed", "identity_before": deepcopy(saved["identity"])}
                    saved["checkpoints"][cp["id"]] = record
                    self._save()
                    try:
                        outcome = self.execute(
                            checkpoint=deepcopy(cp), context=self._context(route)
                        )
                        if type(outcome) is dict:
                            _json(outcome)
                            record["execution"] = deepcopy(outcome)
                            self._save()
                        self._accept(route, cp, outcome)
                        record.update(status="verified")
                    except Exception as error:
                        mutates = (
                            any(step["op"] in _MUTATIONS for step in cp.get("steps", []))
                            or any(cp.get("uses", {}).values())
                            or isinstance(error, ObjectIdentityError)
                        )
                        record.update(
                            status="uncertain" if mutates else "review",
                            reason=str(error),
                            error_type=type(error).__name__,
                        )
                        uncertain |= mutates
                        for check in cp.get("checks", []):
                            self.state["checks"][check["id"]] = {
                                "status": "REVIEW",
                                "reason": str(error),
                                "route": route["id"],
                                "checkpoint": cp["id"],
                            }
                        self._refresh_cases()
                    self._notify(route, cp, record)
                    self._save()
                saved["status"] = "attention" if uncertain else "complete"
            self._refresh_cases()
            self.state["status"] = (
                "complete"
                if all(item["status"] in {"PASS", "FAIL"} for item in self.state["cases"].values())
                else "attention"
            )
        except BaseException:
            self.state["status"] = "interrupted"
            self._save()
            raise
        finally:
            self.state["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 3)
            self._save()
            if self._lock_owned:
                self.lock.unlink(missing_ok=True)
        return deepcopy(self.state)


def _external_refs(steps, bindings):
    """Resolve prior-batch bindings, leaving same-batch captures intact."""
    local = set()

    def visit(value):
        if type(value) is dict:
            if set(value) == {"ref"} and value["ref"] in bindings and value["ref"] not in local:
                return deepcopy(bindings[value["ref"]])
            return {key: visit(item) for key, item in value.items()}
        if type(value) is list:
            return [visit(item) for item in value]
        return value

    resolved = []
    for original in steps:
        step = visit(original)
        target = step.get("target", {})
        if target.get("saved") in bindings and target["saved"] not in local:
            target["name"], target["match"] = bindings[target.pop("saved")], "contains"
            target.pop("index", None)
        resolved.append(step)
        if step.get("capture"):
            local.add(step["capture"]["as"])
    return resolved


def sequence_executor(
    browser,
    *,
    inspect,
    resolve_ambiguity=None,
    wait_interval_ms=100,
    journal_factory=None,
    action_guard=None,
):
    """Adapt checkpoint batches to SequenceRunner and a scoped read-only inspector.

    inspect(checkpoint=..., context=..., sequence=result) returns fresh ``facts``
    and ``identity``. Callers must pass the same browser for one route. The adapter
    carries saved candidate names and the stable detail URL between batches.
    """
    if not callable(inspect):
        raise WorkflowError("inspect must be a read-only callback")
    if journal_factory is not None and not callable(journal_factory):
        raise WorkflowError("journal_factory must be callable")

    def execute(*, checkpoint, context):
        steps = _external_refs(checkpoint.get("steps", []), context.get("bindings", {}))
        identity = context.get("identity")
        expected_url = context.get("expected_url") or (identity["url"] if identity else None)
        result = {"status": "complete", "steps": [], "bindings": {}}
        if steps:
            journal = (
                journal_factory(deepcopy(checkpoint), deepcopy(context))
                if journal_factory
                else None
            )
            runner = SequenceRunner(
                browser,
                steps,
                expected_url=expected_url,
                resolve_ambiguity=resolve_ambiguity,
                wait_interval_ms=wait_interval_ms,
                journal=journal,
                action_guard=action_guard,
            )
            try:
                result = runner.run()
                if journal is not None:
                    result["journal"] = str(journal)
            except Exception as error:
                sequence = deepcopy(runner.result)
                if journal is not None:
                    sequence["journal"] = str(journal)
                return {"status": "stopped", "error": str(error), "sequence": sequence}
        current_context = deepcopy(context)
        current_context["bindings"].update(result.get("bindings", {}))
        observed = inspect(
            checkpoint=deepcopy(checkpoint), context=current_context, sequence=deepcopy(result)
        )
        if type(observed) is not dict:
            raise WorkflowError("Inspector must return observed facts and identity")
        return {
            **observed,
            "status": "complete",
            "bindings": current_context["bindings"],
            "sequence": result,
            "expected_url": result.get("locked_url", expected_url),
        }

    return execute
