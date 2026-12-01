"""调度可共享准备的路线，管理资源锁、测试数据池及副作用次数预算。"""

import hashlib
import json
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from copy import deepcopy
from urllib.parse import urlsplit, urlunsplit

CASE_STATUSES = {"PASS", "FAIL", "REVIEW", "BLOCKED"}


class SchedulingError(ValueError):
    """The supplied schedule or its returned case ownership is invalid."""


class BudgetExhausted(SchedulingError):
    """No authorization remains; no operation is approved."""


class BudgetPersistenceError(SchedulingError):
    """The reservation may have persisted, but no operation is approved."""


class DataPoolError(SchedulingError):
    """A verified combination cannot be assigned under this batch's rules."""


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise SchedulingError(f"{label} must be a nonempty string")


def _json(value):
    try:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")
        )
    except (TypeError, ValueError):
        raise SchedulingError("Scheduling data must be finite JSON values") from None


def _counts(value, label):
    if not isinstance(value, dict):
        raise SchedulingError(f"{label} must be an object")
    for key, count in value.items():
        _text(key, label)
        if type(count) is not int or count < 0:
            raise SchedulingError(f"{label} counts must be nonnegative integers")
    return {key: count for key, count in value.items() if count}


def _identifiers(value, label):
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise SchedulingError(f"{label} must be a list of nonempty strings")
    if len(set(value)) != len(value):
        raise SchedulingError(f"{label} must be unique")


class BudgetGate:
    """Reserve a global quota before mutation; workflow supplies durable storage.

    persist_claim(claim=..., ledger=...) must atomically save the complete ledger
    before returning. Claims are never refunded or replayed. This lock protects
    threads sharing this gate; separate processes require the storage callback
    to supply its own interprocess exclusion.
    """

    def __init__(self, limits, *, used=None, claims=None, persist_claim=None):
        self._limits = _counts(limits, "Authorization limits")
        if not callable(persist_claim):
            raise SchedulingError("Global budget requires a durable persist_claim callback")
        self._persist = persist_claim
        self._lock = threading.RLock()
        self._used = _counts({} if used is None else used, "Consumed budget")
        self._claims = deepcopy([] if claims is None else claims)
        if not isinstance(self._claims, list):
            raise SchedulingError("Budget claims must be a list")
        self._keys, summed = set(), {}
        for claim in self._claims:
            if not isinstance(claim, dict) or set(claim) != {"route_id", "checkpoint_id", "counts"}:
                raise SchedulingError("Saved budget claim has missing or unsupported fields")
            for key in ("route_id", "checkpoint_id"):
                _text(claim[key], key)
            identity = (claim["route_id"], claim["checkpoint_id"])
            if identity in self._keys:
                raise SchedulingError("Saved checkpoint budget claims must be unique")
            self._keys.add(identity)
            counts = _counts(claim["counts"], "Saved claim")
            for key, count in counts.items():
                summed[key] = summed.get(key, 0) + count
        if summed != self._used:
            raise SchedulingError("Consumed global budget must equal its persisted claims")
        if any(count > self._limits.get(key, 0) for key, count in self._used.items()):
            raise SchedulingError("Saved consumption exceeds current authorization")
        self._uncertain, self._persisting = False, False

    @property
    def limits(self):
        return deepcopy(self._limits)

    @classmethod
    def from_ledger(cls, ledger, *, limits, persist_claim):
        if (
            not isinstance(ledger, dict)
            or set(ledger)
            != {
                "version",
                "limits",
                "used",
                "claims",
                "persistence_uncertain",
            }
            or type(ledger["version"]) is not int
            or ledger["version"] != 1
        ):
            raise SchedulingError("Budget ledger must be a supported complete version=1 object")
        if type(ledger["persistence_uncertain"]) is not bool or ledger["persistence_uncertain"]:
            raise BudgetPersistenceError(
                "Uncertain budget persistence requires reconciliation before recovery"
            )
        if _counts(ledger["limits"], "Saved limits") != _counts(limits, "Current limits"):
            raise SchedulingError("Saved limits differ from current authorization")
        return cls(
            limits, used=ledger["used"], claims=ledger["claims"], persist_claim=persist_claim
        )

    def _snapshot(self):
        return {
            "version": 1,
            "limits": deepcopy(self._limits),
            "used": deepcopy(self._used),
            "claims": deepcopy(self._claims),
            "persistence_uncertain": self._uncertain,
        }

    def claim_snapshot(self):
        with self._lock:
            return self._snapshot()

    def summary(self):
        with self._lock:
            return {
                "limits": deepcopy(self._limits),
                "used": deepcopy(self._used),
                "claim_count": len(self._claims),
                "persistence_uncertain": self._uncertain,
            }

    def claim(self, *, route_id, checkpoint_id, counts):
        _text(route_id, "route_id")
        _text(checkpoint_id, "checkpoint_id")
        counts = _counts(counts, "Requested operations")
        with self._lock:
            if self._persisting:
                raise BudgetPersistenceError(
                    "Persistence callback cannot recursively authorize another operation"
                )
            if self._uncertain:
                raise BudgetPersistenceError("Budget persistence is unresolved; no input approved")
            key = (route_id, checkpoint_id)
            if key in self._keys:
                raise BudgetExhausted(
                    "A checkpoint claim is consumed once; inspect its journal before recovery"
                )
            if any(
                self._used.get(name, 0) + count > self._limits.get(name, 0)
                for name, count in counts.items()
            ):
                raise BudgetExhausted("Global authorization exhausted; no input approved")
            # Conservative reservation precedes storage and the caller's input.
            record = {
                "route_id": route_id,
                "checkpoint_id": checkpoint_id,
                "counts": deepcopy(counts),
            }
            self._keys.add(key)
            self._claims.append(record)
            for name, count in counts.items():
                self._used[name] = self._used.get(name, 0) + count
            self._persisting = True
            try:
                persisted = self._persist(claim=deepcopy(record), ledger=self._snapshot())
                if persisted is False:
                    raise BudgetPersistenceError("Storage rejected the reservation")
            except Exception:
                self._uncertain = True
                raise BudgetPersistenceError(
                    "Global reservation persistence failed; no input approved"
                ) from None
            finally:
                self._persisting = False
            return deepcopy(record)


def _pair(record):
    try:
        _text(record.get("brand"), "Brand")
        _text(record.get("product"), "Product")
    except SchedulingError:
        raise DataPoolError("A verified data pair requires nonempty brand and product") from None
    return tuple(record[name].strip().casefold() for name in ("brand", "product"))


class DataPool:
    """Lease existing verified combinations, never synthesize brands or products.

    Verification describes a prior observation, not permanent availability in a
    new environment. The browser action must still verify actual search results.
    One pool instance belongs to one batch; repeat tests explicitly supply the
    original data and must match a known verified pair.
    """

    def __init__(self, combinations, *, batch_id, unique_brand=True, persist_assignment=None):
        _text(batch_id, "Batch id")
        if type(unique_brand) is not bool:
            raise SchedulingError("unique_brand must be a boolean")
        if not isinstance(combinations, list) or not combinations:
            raise DataPoolError("Supply nonempty previously verified brand/product combinations")
        if persist_assignment is not None and not callable(persist_assignment):
            raise DataPoolError("persist_assignment must be callable")
        self.batch_id, self.unique_brand = batch_id, unique_brand
        self._combinations = deepcopy(combinations)
        self._pairs = {}
        for record in self._combinations:
            if not isinstance(record, dict) or record.get("verified") is not True:
                raise DataPoolError("Every data combination must be previously verified")
            pair = _pair(record)
            _json(record)
            if pair in self._pairs:
                raise DataPoolError(
                    "Verified combinations must not contain duplicate brand/product pairs"
                )
            self._pairs[pair] = record
        self._lock = threading.RLock()
        self._assignments, self._used_pairs, self._used_brands = {}, set(), set()
        self._persist, self._uncertain, self._persisting = persist_assignment, False, False

    def _snapshot(self):
        return {
            "version": 1,
            "batch_id": self.batch_id,
            "unique_brand": self.unique_brand,
            "pool_digest": hashlib.sha256(_json(self._combinations).encode()).hexdigest(),
            "assignments": deepcopy(self._assignments),
            "persistence_uncertain": self._uncertain,
        }

    def claim_snapshot(self):
        with self._lock:
            return self._snapshot()

    @classmethod
    def from_snapshot(cls, combinations, snapshot, *, persist_assignment=None):
        if (
            not isinstance(snapshot, dict)
            or set(snapshot)
            != {
                "version",
                "batch_id",
                "unique_brand",
                "pool_digest",
                "assignments",
                "persistence_uncertain",
            }
            or type(snapshot["version"]) is not int
            or snapshot["version"] != 1
        ):
            raise DataPoolError("Data pool snapshot must be a supported complete version=1 object")
        if type(snapshot["persistence_uncertain"]) is not bool or snapshot["persistence_uncertain"]:
            raise DataPoolError("Uncertain data assignment persistence requires reconciliation")
        pool = cls(
            combinations,
            batch_id=snapshot["batch_id"],
            unique_brand=snapshot["unique_brand"],
            persist_assignment=persist_assignment,
        )
        if pool._snapshot()["pool_digest"] != snapshot["pool_digest"]:
            raise DataPoolError("Verified combination definitions changed from the saved batch")
        if not isinstance(snapshot["assignments"], dict):
            raise DataPoolError("Saved data assignments must be an object")
        nonrepeat_pairs, nonrepeat_brands = set(), set()
        for route_id, assignment in snapshot["assignments"].items():
            _text(route_id, "Saved assignment route id")
            if (
                not isinstance(assignment, dict)
                or set(assignment) != {"data", "retest"}
                or type(assignment["retest"]) is not bool
                or not isinstance(assignment["data"], dict)
            ):
                raise DataPoolError("Saved data assignment is invalid")
            chosen = assignment["data"]
            pair = _pair(chosen)
            if pair not in pool._pairs or chosen.get("verified") is not True:
                raise DataPoolError("Saved assignment is not a verified pool combination")
            verified = pool._pairs[pair]
            if not assignment["retest"]:
                if (
                    chosen != verified
                    or pair in nonrepeat_pairs
                    or (pool.unique_brand and pair[0] in nonrepeat_brands)
                ):
                    raise DataPoolError(
                        "Saved nonrepeat assignment violates the batch repetition rule"
                    )
                nonrepeat_pairs.add(pair)
                nonrepeat_brands.add(pair[0])
            elif any(
                key in chosen and key in verified and chosen[key] != verified[key]
                for key in ("industry", "category", "platform", "verification")
            ):
                raise DataPoolError("Saved repeat data conflicts with its verified combination")
            _json(chosen)
            pool._assignments[route_id] = deepcopy(assignment)
            pool._used_pairs.add(pair)
            pool._used_brands.add(pair[0])
        return pool

    def claim(self, route_id, *, retest_data=None):
        _text(route_id, "Route id")
        with self._lock:
            if self._persisting:
                raise DataPoolError("Persistence callback cannot recursively assign data")
            if self._uncertain:
                raise DataPoolError("Data assignment persistence is unresolved")
            if route_id in self._assignments:
                raise DataPoolError("A route data assignment may only be claimed once")
            if retest_data is not None:
                if not isinstance(retest_data, dict):
                    raise DataPoolError("Repeat test data must be an explicit original-data object")
                pair = _pair(retest_data)
                if pair not in self._pairs:
                    raise DataPoolError(
                        "Repeat test brand/product must match a previously verified combination"
                    )
                verified = self._pairs[pair]
                for key in ("industry", "category", "platform"):
                    if key in verified and key in retest_data and verified[key] != retest_data[key]:
                        raise DataPoolError(
                            "Repeat test data conflicts with the verified combination"
                        )
                _json(retest_data)
                chosen = {**deepcopy(verified), **deepcopy(retest_data)}
                # An original-data overlay cannot erase its verification provenance.
                chosen["verified"] = True
                if "verification" in verified:
                    chosen["verification"] = deepcopy(verified["verification"])
                is_retest = True
            else:
                available = [
                    record
                    for pair, record in self._pairs.items()
                    if pair not in self._used_pairs
                    and (not self.unique_brand or pair[0] not in self._used_brands)
                ]
                if not available:
                    raise DataPoolError(
                        "Verified data pool exhausted under this batch repetition rule"
                    )
                chosen, is_retest = deepcopy(available[0]), False
                pair = _pair(chosen)
            self._used_pairs.add(pair)
            self._used_brands.add(pair[0])
            self._assignments[route_id] = {"data": chosen, "retest": is_retest}
            if self._persist is not None:
                self._persisting = True
                try:
                    persisted = self._persist(
                        route_id=route_id,
                        assignment=deepcopy(self._assignments[route_id]),
                        snapshot=self._snapshot(),
                    )
                    if persisted is False:
                        raise DataPoolError("Storage rejected the data assignment")
                except Exception:
                    self._uncertain = True
                    raise DataPoolError(
                        "Data assignment persistence failed; assigned data stays consumed"
                    ) from None
                finally:
                    self._persisting = False
            return deepcopy(self._assignments[route_id])

    def summary(self):
        with self._lock:
            remaining = sum(
                pair not in self._used_pairs
                and (not self.unique_brand or pair[0] not in self._used_brands)
                for pair in self._pairs
            )
            return {
                "batch_id": self.batch_id,
                "assignment_count": len(self._assignments),
                "used_brand_count": len(self._used_brands),
                "remaining_combinations": remaining,
                "unique_brand": self.unique_brand,
                "persistence_uncertain": self._uncertain,
                "durable_storage_supplied": self._persist is not None,
            }


class RouteLease:
    """Execution context; a callback must obey eligible_cases before performing input."""

    def __init__(
        self, route, *, eligible_cases, blocked_cases, external_case_results, data, budget
    ):
        self._route_id = route["id"]
        self._session_id = route.get("session_id", self._route_id)
        self._identity = deepcopy(route.get("identity"))
        self._eligible_cases = tuple(eligible_cases)
        self._blocked_cases = deepcopy(blocked_cases)
        self._external_case_results = deepcopy(external_case_results)
        self._data = deepcopy(data.get("data")) if data else None
        self._retest = bool(data and data["retest"])
        self._budget = budget
        self._route_limits = _counts(route.get("budget", {}), "Route budget")
        self._used, self._claimed = {}, set()
        self._lock = threading.Lock()

    @property
    def route_id(self):
        return self._route_id

    @property
    def session_id(self):
        return self._session_id

    @property
    def identity(self):
        return deepcopy(self._identity)

    @property
    def eligible_cases(self):
        return self._eligible_cases

    @property
    def blocked_cases(self):
        return deepcopy(self._blocked_cases)

    @property
    def external_case_results(self):
        return deepcopy(self._external_case_results)

    @property
    def data(self):
        return deepcopy(self._data)

    @property
    def retest(self):
        return self._retest

    def claim(self, checkpoint_id, counts):
        _text(checkpoint_id, "Checkpoint id")
        counts = _counts(counts, "Requested route operations")
        with self._lock:
            if checkpoint_id in self._claimed:
                raise BudgetExhausted("Route checkpoint claim may only be consumed once")
            if any(
                self._used.get(key, 0) + count > self._route_limits.get(key, 0)
                for key, count in counts.items()
            ):
                raise BudgetExhausted("Route authorization exhausted; no input approved")
            if self._budget is None:
                raise BudgetExhausted("No global operation budget was supplied")
            record = self._budget.claim(
                route_id=self.route_id, checkpoint_id=checkpoint_id, counts=counts
            )
            self._claimed.add(checkpoint_id)
            for key, count in counts.items():
                self._used[key] = self._used.get(key, 0) + count
            return record


class ResourceLocks:
    """Share this registry when several schedulers use the same browser objects."""

    def __init__(self):
        self._guard, self._locks = threading.Lock(), {}

    def acquire(self, names):
        with self._guard:
            locks = [self._locks.setdefault(name, threading.Lock()) for name in sorted(names)]
        acquired = []
        try:
            for lock in locks:
                lock.acquire()
                acquired.append(lock)
        except BaseException:
            self.release(acquired)
            raise
        return acquired

    @staticmethod
    def release(locks):
        for lock in reversed(locks):
            lock.release()


SHARED_RESOURCE_LOCKS = ResourceLocks()


class RouteScheduler:
    """Dispatch independent routes; case-level results remain the only dependency truth."""

    def __init__(
        self,
        routes,
        cases,
        run_route,
        *,
        max_workers=1,
        data_pool=None,
        budget=None,
        resource_locks=None,
    ):
        if type(max_workers) is not int or max_workers not in {1, 2}:
            raise SchedulingError("max_workers must be one or two")
        if not callable(run_route):
            raise SchedulingError("run_route must be callable")
        if data_pool is not None and not isinstance(data_pool, DataPool):
            raise SchedulingError("data_pool must be a DataPool")
        if budget is not None and not isinstance(budget, BudgetGate):
            raise SchedulingError("budget must be a BudgetGate")
        if resource_locks is not None and not isinstance(resource_locks, ResourceLocks):
            raise SchedulingError("resource_locks must be a ResourceLocks")
        self.routes, self.cases = deepcopy(routes), deepcopy(cases)
        _json([self.routes, self.cases])
        if (
            not isinstance(self.routes, list)
            or not self.routes
            or not isinstance(self.cases, list)
            or not self.cases
        ):
            raise SchedulingError("Supply nonempty routes and case definitions")
        self._case_map, self._route_map, self._owner = {}, {}, {}
        for case in self.cases:
            if not isinstance(case, dict):
                raise SchedulingError("Case definition must be an object")
            _text(case.get("id"), "Case id")
            _identifiers(case.get("depends_on", []), "Case dependencies")
            if case["id"] in self._case_map:
                raise SchedulingError("Case ids must be unique")
            self._case_map[case["id"]] = case
        for route in self.routes:
            if not isinstance(route, dict):
                raise SchedulingError("Route must be an object")
            _text(route.get("id"), "Route id")
            if route["id"] in self._route_map:
                raise SchedulingError("Route ids must be unique")
            _identifiers(route.get("cases"), "Route cases")
            if not route["cases"]:
                raise SchedulingError("Route must cover at least one case")
            _identifiers(route.get("resources", []), "Shared resources")
            _counts(route.get("budget", {}), "Route budget")
            if max_workers > 1 or "session_id" in route:
                _text(route.get("session_id"), "Parallel route session_id")
            if type(route.get("data_request", "retest_data" in route)) is not bool:
                raise SchedulingError("data_request must be a boolean")
            if "retest_data" in route and route.get("data_request") is False:
                raise SchedulingError("Explicit repeat data requires data_request")
            if route.get("data_request", "retest_data" in route) and data_pool is None:
                raise DataPoolError("Requested data assignment requires a verified DataPool")
            if (
                route.get("identity") is not None
                and route.get("data_request", "retest_data" in route)
                and "retest_data" not in route
            ):
                raise DataPoolError(
                    "An existing scheme must retain its original data; supply explicit repeat data"
                )
            for case_id in route["cases"]:
                if case_id not in self._case_map or case_id in self._owner:
                    raise SchedulingError("Each existing case must belong to exactly one route")
                self._owner[case_id] = route["id"]
            self._route_map[route["id"]] = route
        if self._owner.keys() != self._case_map.keys():
            raise SchedulingError("Every case must belong to a route")
        self._dependencies = {route["id"]: set() for route in self.routes}
        for case in self.cases:
            owner = self._owner[case["id"]]
            for dependency in case.get("depends_on", []):
                if dependency not in self._case_map or dependency == case["id"]:
                    raise SchedulingError("Dependency must reference another existing case")
                dependency_owner = self._owner[dependency]
                if dependency_owner != owner:
                    self._dependencies[owner].add(dependency_owner)
        self._acyclic(
            {key: set(case.get("depends_on", [])) for key, case in self._case_map.items()}, "Case"
        )
        self._acyclic(self._dependencies, "Route; split interleaved prerequisite routes")
        self._resources = {route["id"]: self._resource_names(route) for route in self.routes}
        self.run_route, self.max_workers, self.data_pool, self.budget = (
            run_route,
            max_workers,
            data_pool,
            budget,
        )
        self.resource_locks = resource_locks or SHARED_RESOURCE_LOCKS
        self._started = False

    @staticmethod
    def _acyclic(graph, label):
        visiting, visited = set(), set()

        def visit(node):
            if node in visiting:
                raise SchedulingError(f"{label} dependencies contain a cycle")
            if node in visited:
                return
            visiting.add(node)
            for child in graph[node]:
                visit(child)
            visiting.remove(node)
            visited.add(node)

        for node in graph:
            visit(node)

    @staticmethod
    def _resource_names(route):
        resources = {"session:" + route.get("session_id", route["id"])}
        resources.update("shared:" + resource for resource in route.get("resources", []))
        identity = route.get("identity")
        if identity is not None:
            if not isinstance(identity, dict):
                raise SchedulingError("Existing business identity must be an object")
            _text(identity.get("url"), "Existing object URL")
            parsed = urlsplit(identity["url"])
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise SchedulingError("Existing object URL must be HTTP or HTTPS")
            normalized = urlunsplit(
                (
                    parsed.scheme.lower(),
                    parsed.netloc.lower(),
                    parsed.path.rstrip("/"),
                    parsed.query,
                    "",
                )
            )
            resources.add("object-url:" + normalized)
            if "object_id" in identity:
                _text(identity["object_id"], "Existing object id")
                resources.add("object-id:" + parsed.netloc.lower() + ":" + identity["object_id"])
        return resources

    def _eligibility(self, route, case_results):
        blocked, external = {}, {}
        for case_id in route["cases"]:
            for dependency in self._case_map[case_id].get("depends_on", []):
                if self._owner[dependency] != route["id"]:
                    observed = case_results.get(
                        dependency, {"status": "REVIEW", "reason": "missing_dependency_result"}
                    )
                    external[dependency] = deepcopy(observed)
                    if observed["status"] != "PASS":
                        blocked[case_id] = {
                            "status": "BLOCKED",
                            "reason": "prerequisite_case_not_passed",
                            "dependencies": [dependency],
                        }
        self._propagate_blocked(route, blocked)
        eligible = [case_id for case_id in route["cases"] if case_id not in blocked]
        return eligible, blocked, external

    def _propagate_blocked(self, route, blocked):
        changed = True
        while changed:
            changed = False
            for case_id in route["cases"]:
                unavailable = [
                    dep for dep in self._case_map[case_id].get("depends_on", []) if dep in blocked
                ]
                if unavailable and case_id not in blocked:
                    blocked[case_id] = {
                        "status": "BLOCKED",
                        "reason": "prerequisite_case_not_passed",
                        "dependencies": unavailable,
                    }
                    changed = True

    def _execute(self, route, lease):
        started = time.perf_counter()
        locks = self.resource_locks.acquire(self._resources[route["id"]])
        try:
            outcome = self.run_route(deepcopy(route), lease)
            if not isinstance(outcome, dict) or not isinstance(outcome.get("cases"), dict):
                raise SchedulingError("Route callback must return an explicit cases result map")
            if not set(outcome["cases"]) <= set(route["cases"]):
                raise SchedulingError("Route callback returned cases owned by another route")
            if route.get("identity") is not None and "identity" in outcome:
                original, actual = route["identity"], outcome["identity"]
                if not isinstance(actual, dict) or any(
                    actual.get(key) != original[key]
                    for key in ("url", "platform", "object_id")
                    if key in original
                ):
                    raise SchedulingError("An existing scheme binding changed during the route")
            _json(outcome)
            return outcome, round((time.perf_counter() - started) * 1000, 3), None
        except Exception as error:
            return {}, round((time.perf_counter() - started) * 1000, 3), type(error).__name__
        finally:
            self.resource_locks.release(locks)

    def _finish(self, route, lease, outcome, elapsed, error, known):
        cases = deepcopy(lease.blocked_cases)
        for case_id in lease.eligible_cases:
            raw = outcome.get("cases", {}).get(case_id)
            if (
                not isinstance(raw, dict)
                or not isinstance(raw.get("status"), str)
                or raw["status"] not in CASE_STATUSES
            ):
                no_permission = error in {
                    "BudgetExhausted",
                    "BudgetPersistenceError",
                    "DataPoolError",
                }
                cases[case_id] = {
                    "status": "BLOCKED" if no_permission else "REVIEW",
                    "reason": "operation_or_data_permission_unavailable"
                    if no_permission
                    else ("route_callback_error" if error else "missing_or_invalid_case_result"),
                }
            else:
                # Compact result; complete checks and evidence belong in workflow journals.
                keys = ("status", "reason", "required_checks", "covered", "total")
                cases[case_id] = {key: deepcopy(raw[key]) for key in keys if key in raw}
                if isinstance(raw.get("checks"), list):
                    cases[case_id]["checks"] = [
                        {
                            key: deepcopy(check[key])
                            for key in ("id", "status", "reason")
                            if key in check
                        }
                        for check in raw["checks"]
                        if isinstance(check, dict)
                    ]
        changed = True
        while changed:
            changed = False
            combined = known | cases
            for case_id in route["cases"]:
                failed = [
                    dep
                    for dep in self._case_map[case_id].get("depends_on", [])
                    if combined.get(dep, {}).get("status") != "PASS"
                ]
                if failed and cases[case_id]["status"] != "BLOCKED":
                    cases[case_id] = {
                        "status": "BLOCKED",
                        "reason": "prerequisite_case_not_passed",
                        "dependencies": failed,
                        "observed_status": cases[case_id]["status"],
                    }
                    changed = True
        status = (
            "complete"
            if all(c["status"] == "PASS" for c in cases.values())
            else "completed_with_findings"
        )
        if error:
            status = "error"
        elif not lease.eligible_cases:
            status = "blocked"
        result = {"status": status, "elapsed_ms": elapsed, "cases": cases}
        if error:
            result["error_type"] = error
        if "identity" in outcome:
            result["identity"] = deepcopy(outcome["identity"])
        elif lease.identity is not None:
            result["identity"] = deepcopy(lease.identity)
        for key in ("journal", "metrics"):
            if key in outcome:
                result[key] = deepcopy(outcome[key])
        return result

    def run(self):
        if self._started:
            raise SchedulingError(
                "A schedule may only run once; recover using its persisted ledgers"
            )
        self._started = True
        started = time.perf_counter()
        pending = [route["id"] for route in self.routes]
        running, occupied, completed, results, cases = {}, set(), set(), {}, {}
        with ThreadPoolExecutor(
            max_workers=self.max_workers, thread_name_prefix="jev-route"
        ) as executor:
            while pending or running:
                progressed = False
                for route_id in pending.copy():
                    if len(running) >= self.max_workers:
                        break
                    if (
                        not self._dependencies[route_id] <= completed
                        or self._resources[route_id] & occupied
                    ):
                        continue
                    route = self._route_map[route_id]
                    eligible, blocked, external = self._eligibility(route, cases)
                    assignment, error = None, None
                    if eligible and route.get("data_request", "retest_data" in route):
                        try:
                            assignment = self.data_pool.claim(
                                route_id, retest_data=route.get("retest_data")
                            )
                        except DataPoolError:
                            error = "DataPoolError"
                            blocked.update(
                                {
                                    case_id: {
                                        "status": "BLOCKED",
                                        "reason": "verified_data_unavailable",
                                    }
                                    for case_id in eligible
                                }
                            )
                            eligible = []
                    lease = RouteLease(
                        route,
                        eligible_cases=eligible,
                        blocked_cases=blocked,
                        external_case_results=external,
                        data=assignment,
                        budget=self.budget,
                    )
                    pending.remove(route_id)
                    progressed = True
                    if not eligible:
                        result = self._finish(route, lease, {}, 0, error, cases)
                        results[route_id], cases = result, cases | result["cases"]
                        completed.add(route_id)
                        continue
                    future = executor.submit(self._execute, route, lease)
                    running[future] = (route, lease)
                    occupied.update(self._resources[route_id])
                if running:
                    finished, _ = wait(running, return_when=FIRST_COMPLETED)
                    for future in finished:
                        route, lease = running.pop(future)
                        outcome, elapsed, error = future.result()
                        result = self._finish(route, lease, outcome, elapsed, error, cases)
                        results[route["id"]], cases = result, cases | result["cases"]
                        completed.add(route["id"])
                        occupied.difference_update(self._resources[route["id"]])
                elif pending and not progressed:
                    raise SchedulingError(
                        "No route can progress; inspect dependency and resource ownership"
                    )
        result = {
            "status": "complete"
            if all(c["status"] == "PASS" for c in cases.values())
            else "completed_with_findings",
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 3),
            "routes": {route["id"]: results[route["id"]] for route in self.routes},
            "cases": {case["id"]: cases[case["id"]] for case in self.cases},
        }
        if self.budget is not None:
            result["budget"] = self.budget.summary()
        if self.data_pool is not None:
            result["data_pool"] = self.data_pool.summary()
        return result
