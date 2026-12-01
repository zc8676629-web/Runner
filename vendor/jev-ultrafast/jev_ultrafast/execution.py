"""校验并运行已组装工作流，协调资源锁、额度、恢复账本和结果汇总。"""

import hashlib
import json
import os
import re
import stat
import threading
import time
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from .browser import Browser as NativeBrowser
from .evidence import EvidenceCollector, render_issue_list
from .inspection import DOMInspector
from .operation_policy import OperationPolicyError, operation_guard, validate_operation_policy
from .scheduling import BudgetGate, DataPool, DataPoolError, RouteScheduler
from .workflow import WorkflowRunner, sequence_executor, validate_workflow

try:
    import fcntl
except ImportError:
    fcntl = None

MUTATIONS = {
    "click",
    "fill",
    "select",
    "key",
    "calendar",
    "calendar_navigate",
    "reveal",
    "reset_scroll",
}


class ExecutionError(ValueError):
    """Execution configuration, authorization or durable ownership is invalid."""


class _BrowserResources:
    """Process-wide physical ownership, including a conservative unknown-resource gate."""

    def __init__(self):
        self._condition = threading.Condition()
        self._active = set()
        self._unknown_active = False
        self._unknown_waiting = 0

    def acquire(self, resource):
        with self._condition:
            if resource is None:
                self._unknown_waiting += 1
                try:
                    while self._unknown_active or self._active:
                        self._condition.wait()
                    self._unknown_active = True
                finally:
                    self._unknown_waiting -= 1
                    self._condition.notify_all()
            else:
                while self._unknown_active or self._unknown_waiting or resource in self._active:
                    self._condition.wait()
                self._active.add(resource)

    def release(self, resource):
        with self._condition:
            if resource is None:
                self._unknown_active = False
            else:
                self._active.remove(resource)
            self._condition.notify_all()


_RUNTIME_BROWSER_RESOURCES = _BrowserResources()


def _browser_lock_directory():
    """One fixed per-user directory, independent of run/output/session aliases."""
    return Path.home() / ".cache" / "jev-ultrafast" / "browser-resource-locks"


def _open_browser_lock_directory():
    path = _browser_lock_directory()
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid():
            raise ExecutionError("Browser lock directory must be owned by the current user")
        os.fchmod(descriptor, 0o700)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _open_browser_lock_file(directory, name):
    descriptor = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or metadata.st_nlink != 1
            or metadata.st_size != 0
        ):
            raise ExecutionError("Browser lock file must be an empty private regular file")
        os.fchmod(descriptor, 0o600)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


@contextmanager
def _file_browser_resource(resource):
    """Cross-process locks: known shared gate then target; unknown exclusive gate.

    Lock files are empty and never unlinked on release: unlinking a locked inode
    would allow another process to lock a replacement and enter concurrently.
    Chrome identity appears only in a hashed filename, never file content.
    """
    if fcntl is None:
        raise ExecutionError(
            "Physical browser isolation requires Unix fcntl.flock; no input was authorized"
        )
    directory, descriptors = None, []
    try:
        try:
            directory = _open_browser_lock_directory()
            gate = _open_browser_lock_file(directory, "global.lock")
            descriptors.append(gate)
            fcntl.flock(gate, fcntl.LOCK_EX if resource is None else fcntl.LOCK_SH)
            if resource is not None:
                encoded = json.dumps(resource, ensure_ascii=False, separators=(",", ":")).encode()
                name = hashlib.sha256(encoded).hexdigest() + ".lock"
                target = _open_browser_lock_file(directory, name)
                descriptors.append(target)
                fcntl.flock(target, fcntl.LOCK_EX)
        except OSError as error:
            raise ExecutionError(
                "Private browser file locks are unavailable; no input was authorized"
            ) from error
        yield
    finally:
        # Closing each descriptor releases its flock, even after interruption.
        # The target closes before the shared global gate.
        for descriptor in reversed(descriptors):
            os.close(descriptor)
        if directory is not None:
            os.close(directory)


def _physical_browser_resource(browser):
    """Adapters must supply a server-observed Chrome target, never a session alias.

    resource_identity is the explicit adapter contract: ('chrome-target', target_id).
    NativeBrowser owns the actual target returned by Chrome. An arbitrary object's
    target/session field does not prove physical identity and remains unknown.
    """
    try:
        resource = getattr(browser, "resource_identity", None)
        if resource is None and isinstance(browser, NativeBrowser):
            resource = ("chrome-target", browser.target)
    except Exception:
        return None
    if (
        type(resource) is not tuple
        or len(resource) != 2
        or resource[0] != "chrome-target"
        or type(resource[1]) is not str
        or not resource[1].strip()
        or len(resource[1]) > 512
    ):
        return None
    return resource


@contextmanager
def _locked_browser(browser):
    resource, acquired, close_attempted = None, False, False
    try:
        resource = _physical_browser_resource(browser)
        _RUNTIME_BROWSER_RESOURCES.acquire(resource)
        acquired = True
        with _file_browser_resource(resource):
            try:
                yield
            finally:
                close_attempted = True
                browser.close()
    finally:
        try:
            if not close_attempted:
                browser.close()
        finally:
            if acquired:
                _RUNTIME_BROWSER_RESOURCES.release(resource)


def _json(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
    except (ValueError, TypeError):
        raise ExecutionError("Execution configuration must be finite JSON") from None


def plan_hash(plan):
    return hashlib.sha256(_json(plan).encode()).hexdigest()


def _counts(value):
    if not isinstance(value, dict) or any(
        not isinstance(k, str) or not k.strip() or type(v) is not int or v < 0
        for k, v in value.items()
    ):
        raise ExecutionError("Authorization budget must contain nonnegative integer counts")
    return {key: count for key, count in value.items() if count}


def _environment(value):
    if not isinstance(value, str):
        raise ExecutionError("Environment must be an absolute HTTP(S) URL prefix")
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ExecutionError(
            "Environment must be an absolute HTTP(S) URL prefix without credentials"
        )
    return value.rstrip("/") + "/"


def _in_environment(url, environment):
    if not isinstance(url, str):
        return False
    actual, expected = urlsplit(url), urlsplit(environment)
    return (actual.scheme.lower(), actual.netloc.lower()) == (
        expected.scheme.lower(),
        expected.netloc.lower(),
    ) and (actual.path == expected.path.rstrip("/") or actual.path.startswith(expected.path))


def validate_execution(
    plan, *, workers=1, authorization=None, identity_sources=None, require_authorization=False
):
    """Validate all definitions without browser, model, output files or background threads."""
    if not isinstance(plan, dict):
        raise ExecutionError("Supply a workflow object")
    raw = deepcopy(plan)
    config = raw.pop("execution", {})
    if not isinstance(config, dict) or set(config) - {
        "environment",
        "identity_sources",
        "route_options",
        "data_pool",
    }:
        raise ExecutionError("Execution configuration has unsupported fields")
    prepared = validate_workflow(raw)
    try:
        forbidden = validate_operation_policy(prepared, authorization)
    except OperationPolicyError as error:
        raise ExecutionError(str(error)) from error
    environment = config.get("environment")
    if environment is not None:
        environment = _environment(environment)
    sources = identity_sources if identity_sources is not None else config.get("identity_sources")
    options = config.get("route_options", {})
    if not isinstance(options, dict) or not set(options) <= {
        route["id"] for route in prepared["routes"]
    }:
        raise ExecutionError("Route options must name existing routes")
    routes = deepcopy(prepared["routes"])
    for route in routes:
        extra = options.get(route["id"], {})
        if not isinstance(extra, dict) or set(extra) - {
            "session_id",
            "resources",
            "data_request",
            "retest_data",
        }:
            raise ExecutionError("Route options have unsupported fields")
        route.update(deepcopy(extra))
    data_definition = config.get("data_pool")
    pool = None
    if data_definition is not None:
        if not isinstance(data_definition, dict) or set(data_definition) - {
            "batch_id",
            "combinations",
            "unique_brand",
        }:
            raise ExecutionError("Data pool configuration has unsupported fields")
        pool = DataPool(
            data_definition.get("combinations"),
            batch_id=data_definition.get("batch_id"),
            unique_brand=data_definition.get("unique_brand", True),
        )
    RouteScheduler(routes, prepared["cases"], lambda *_: {}, max_workers=workers, data_pool=pool)
    mutates = any(
        cp.get("uses")
        and any(cp["uses"].values())
        or any(step["op"] in MUTATIONS for step in cp.get("steps", []))
        for route in prepared["routes"]
        for cp in route["checkpoints"]
    )
    if authorization is not None:
        if not isinstance(authorization, dict):
            raise ExecutionError("Authorization must be an object")
        granted_environment = _environment(authorization.get("environment"))
        if environment is not None and granted_environment != environment:
            raise ExecutionError("Authorization does not match the planned environment")
        environment = granted_environment
        if authorization.get("plan_hash") is not None and authorization["plan_hash"] != plan_hash(
            plan
        ):
            raise ExecutionError("Authorization was granted for a different plan")
        granted = _counts(authorization.get("budget", {}))
        if any(count > granted.get(key, 0) for key, count in prepared.get("budget", {}).items()):
            raise ExecutionError("Planned operation count exceeds explicit authorization")
    elif mutates and require_authorization:
        raise ExecutionError("Mutation requires explicit confirmed authorization")
    if mutates and require_authorization:
        if (
            authorization.get("confirmed") is not True
            or authorization.get("allow_ui_actions") is not True
        ):
            raise ExecutionError("Mutation requires confirmed=true and allow_ui_actions=true")
    if environment:
        for route in prepared["routes"]:
            if route.get("identity") and not _in_environment(route["identity"]["url"], environment):
                raise ExecutionError("A route identity is outside the authorized environment")
    DOMInspector(None, sources)  # Schema validation only; never reads a page.
    return {
        "plan": prepared,
        "routes": routes,
        "configuration": config,
        "identity_sources": sources,
        "environment": environment,
        "mutates": bool(mutates),
        "plan_hash": plan_hash(plan),
        "route_count": len(routes),
        "case_count": len(prepared["cases"]),
        "browser_calls": 0,
        "model_calls": 0,
        "forbidden_operations": sorted(forbidden),
    }


def _atomic_write(path, value, *, durable=False):
    if path.is_symlink():
        raise ExecutionError("Output must not replace a symlink")
    temporary = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as file:
            file.write(value if isinstance(value, str) else _json(value))
            if durable:
                file.flush()
                os.fsync(file.fileno())
        temporary.replace(path)
        if durable:
            descriptor = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    finally:
        temporary.unlink(missing_ok=True)


def _read_json(path):
    if path.is_symlink() or not path.is_file():
        raise ExecutionError("Recovery requires existing regular JSON files")
    return json.loads(path.read_text(encoding="utf-8"))


class _ScopedBudget(BudgetGate):
    namespace = ""

    def claim(self, *, route_id, checkpoint_id, counts):
        key = f"{self.namespace}/{route_id}" if self.namespace else route_id
        return super().claim(route_id=key, checkpoint_id=checkpoint_id, counts=counts)


class _RecoverableDataPool(DataPool):
    """Reissue the existing route lease on recovery, without allocating a new pair."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._restored_routes, self._returned_routes = set(), set()

    @classmethod
    def from_snapshot(cls, *args, **kwargs):
        pool = super().from_snapshot(*args, **kwargs)
        pool._restored_routes = set(pool.claim_snapshot()["assignments"])
        return pool

    def claim(self, route_id, *, retest_data=None):
        with self._lock:
            if route_id in self._restored_routes:
                if route_id in self._returned_routes:
                    raise DataPoolError("A recovered route data lease may only be returned once")
                assignment = deepcopy(self._assignments[route_id])
                if retest_data is not None and any(
                    assignment["data"].get(key) != value for key, value in retest_data.items()
                ):
                    raise DataPoolError("Explicit repeat data changed during recovery")
                self._returned_routes.add(route_id)
                return assignment
        return super().claim(route_id, retest_data=retest_data)


def _budget(path, limits, *, namespace, resume):
    path.parent.mkdir(parents=True, exist_ok=True)

    def persist(*, claim, ledger):
        lock = path.with_name(path.name + ".lock")
        owned = False
        try:
            with lock.open("x", encoding="utf-8") as file:
                file.write(namespace)
            owned = True
            previous = deepcopy(ledger)
            previous["claims"].pop()
            for key, count in claim["counts"].items():
                previous["used"][key] -= count
                if previous["used"][key] == 0:
                    del previous["used"][key]
            if path.exists() and _read_json(path) != previous:
                raise ExecutionError("Global authorization ledger changed; reconcile before input")
            _atomic_write(path, ledger, durable=True)
        finally:
            if owned:
                lock.unlink(missing_ok=True)

    if path.exists():
        gate = _ScopedBudget.from_ledger(_read_json(path), limits=limits, persist_claim=persist)
    else:
        if resume:
            raise ExecutionError("Persisted global authorization ledger is missing")
        gate = _ScopedBudget(limits, persist_claim=persist)
        # Exclusive initial creation prevents erasing another run's consumption.
        with path.open("x", encoding="utf-8") as file:
            file.write(_json(gate.claim_snapshot()))
            file.flush()
            os.fsync(file.fileno())
    gate.namespace = namespace
    return gate


def _projection(plan, route, eligible, blocked):
    """Keep proved prerequisites; refuse unexplained mutation branch removal."""
    selected = [deepcopy(case) for case in plan["cases"] if case["id"] in eligible]
    local_ids = set(eligible)
    for case in selected:
        case["depends_on"] = [
            dependency for dependency in case.get("depends_on", []) if dependency in local_ids
        ]
    child = {
        key: deepcopy(route[key])
        for key in ("id", "cases", "inputs", "identity", "budget", "checkpoints")
        if key in route
    }
    child["cases"] = list(eligible)
    if blocked:
        needed = {key for case in selected for key in case["requires"]}
        direct = needed.copy()
        excluded = {
            key for case in plan["cases"] if case["id"] in blocked for key in case["requires"]
        }
        origins = {
            check["id"]: index
            for index, cp in enumerate(child["checkpoints"])
            for check in cp.get("checks", [])
        }
        changed = True
        while changed:
            changed = False
            for key in needed.copy():
                for required in child["checkpoints"][origins[key]].get("requires", []):
                    if required not in needed:
                        needed.add(required)
                        changed = True
        if needed & (excluded - direct):
            return None
        last = max(origins[key] for key in needed)
        kept = []
        for cp in child["checkpoints"][: last + 1]:
            check_ids = {check["id"] for check in cp.get("checks", [])}
            mutates = any(step["op"] in MUTATIONS for step in cp.get("steps", [])) or any(
                cp.get("uses", {}).values()
            )
            if mutates and check_ids and check_ids <= excluded and not check_ids & needed:
                return None
            cp["checks"] = [check for check in cp.get("checks", []) if check["id"] in needed]
            if cp.get("steps") or cp["checks"]:
                kept.append(cp)
        child["checkpoints"] = kept
    return validate_workflow(
        {"version": 1, "cases": selected, "routes": [child], "budget": child.get("budget", {})}
    )


def _display(value, limit=6000):
    if value is None:
        return "未观察到"
    text = value if isinstance(value, str) else _json(value)
    return text[:limit] + ("…" if len(text) > limit else "")


def run_workflow(
    plan,
    browser_factory,
    output_dir,
    authorization=None,
    judge=None,
    collector=None,
    resume=False,
    *,
    workers=1,
    verify=None,
    identity_sources=None,
    budget_path=None,
    budget_namespace=None,
    wait_interval_ms=100,
):
    """Run explicit routes in one call and persist per-case results without opening a preview.

    verify, if supplied, must be read-only and accepts route/browser/checkpoint/
    context/record. Without it, an uncertain checkpoint receives a bounded DOM
    observation and stays unconfirmed; its mutation is never replayed.

    wait_interval_ms is the polling fallback handed to every readiness wait in
    this run. It defaults to the compatible 100 ms; a batch may raise it (for
    example 200 ms) without touching the readiness API itself.
    """
    if type(wait_interval_ms) is not int or not 1 <= wait_interval_ms <= 1000:
        raise ExecutionError("wait_interval_ms must be an integer between 1 and 1000")
    started = time.perf_counter()
    prepared = validate_execution(
        plan,
        workers=workers,
        authorization=authorization,
        identity_sources=identity_sources,
        require_authorization=True,
    )
    if not callable(browser_factory) or (verify is not None and not callable(verify)):
        raise ExecutionError("Browser factory and optional verifier must be callable")
    output = Path(output_dir).expanduser().absolute()
    if output.is_symlink():
        raise ExecutionError("Output directory must not be a symlink")
    output.mkdir(parents=True, exist_ok=True)
    lock_path, metadata_path = output / "execution.lock", output / "execution.json"
    if lock_path.exists() or lock_path.is_symlink():
        raise ExecutionError("This output directory is already executing; inspect its lock")
    owned_lock = False
    owned_collector = collector is None
    records, text_issues, result_lock = [], [], threading.Lock()
    try:
        with lock_path.open("x", encoding="utf-8") as file:
            file.write("workflow")
        owned_lock = True
        limits = _counts(authorization.get("budget", {})) if authorization else {}
        ledger_name = budget_path or (authorization.get("ledger_path") if authorization else None)
        ledger_path = (
            Path(ledger_name).expanduser().absolute()
            if ledger_name
            else output / "global-budget.json"
        )
        source_hash = plan_hash(prepared["identity_sources"])
        if resume:
            metadata = _read_json(metadata_path)
            if metadata.get("plan_hash") != prepared["plan_hash"]:
                raise ExecutionError("Recovery requires the exact original plan")
            previous_result_path = output / "results.json"
            if previous_result_path.exists():
                previous = _read_json(previous_result_path)
                text_issues.extend(deepcopy(previous.get("issues", [])))
        else:
            if metadata_path.exists() or metadata_path.is_symlink():
                raise ExecutionError(
                    "Execution metadata already exists; use resume after inspecting the journal"
                )
            metadata = {
                "version": 1,
                "run_id": uuid4().hex,
                "plan_hash": prepared["plan_hash"],
                "environment": prepared["environment"],
                "identity_sources_hash": source_hash,
                "global_budget_ledger": str(ledger_path),
            }
            metadata["budget_namespace"] = (
                metadata["run_id"] if budget_namespace is None else budget_namespace
            )
            _atomic_write(metadata_path, metadata, durable=True)
        if metadata.get("environment") != prepared["environment"]:
            raise ExecutionError("Recovery environment changed")
        if metadata.get("identity_sources_hash") != source_hash or metadata.get(
            "global_budget_ledger"
        ) != str(ledger_path):
            raise ExecutionError(
                "Recovery changed identity sources or the global authorization ledger"
            )
        namespace = metadata.get("budget_namespace", metadata["run_id"])
        if not isinstance(namespace, str) or (
            budget_namespace is not None and namespace != budget_namespace
        ):
            raise ExecutionError("Recovery budget namespace changed")
        gate = _budget(ledger_path, limits, namespace=namespace, resume=resume)
        if not resume and any(
            count > limits.get(key, 0) - gate.summary()["used"].get(key, 0)
            for key, count in prepared["plan"].get("budget", {}).items()
        ):
            raise ExecutionError("Remaining global authorization cannot cover this new plan")
        routes_dir, images_dir = output / "routes", output / "evidence"
        routes_dir.mkdir(exist_ok=True)
        images_dir.mkdir(exist_ok=True)
        if owned_collector:
            collector = EvidenceCollector(images_dir)
        pool = None
        definition = prepared["configuration"].get("data_pool")
        if definition:
            pool_path = output / "data-pool.json"

            def persist_pool(**values):
                _atomic_write(pool_path, values["snapshot"], durable=True)

            if resume:
                pool = _RecoverableDataPool.from_snapshot(
                    definition["combinations"],
                    _read_json(pool_path),
                    persist_assignment=persist_pool,
                )
            else:
                pool = DataPool(
                    definition["combinations"],
                    batch_id=definition["batch_id"],
                    unique_brand=definition.get("unique_brand", True),
                    persist_assignment=persist_pool,
                )
                _atomic_write(pool_path, pool.claim_snapshot(), durable=True)
        case_map = {case["id"]: case for case in prepared["plan"]["cases"]}

        def route_callback(route, lease):
            if lease.data is not None and any(
                route.get("inputs", {}).get(key) != lease.data[key]
                for key in ("brand", "product", "industry", "category", "platform")
                if key in lease.data and key in route.get("inputs", {})
            ):
                return {
                    "cases": {
                        case: {
                            "status": "BLOCKED",
                            "reason": "Prepared inputs conflict with verified data",
                        }
                        for case in lease.eligible_cases
                    }
                }
            child = _projection(prepared["plan"], route, lease.eligible_cases, lease.blocked_cases)
            if child is None:
                return {
                    "cases": {
                        case: {"status": "BLOCKED", "reason": "Branch cannot be safely projected"}
                        for case in lease.eligible_cases
                    }
                }
            journal = routes_dir / (hashlib.sha256(route["id"].encode()).hexdigest()[:20] + ".json")
            route_plan_path = journal.with_suffix(".plan.json")
            if resume and journal.exists():
                if _read_json(route_plan_path) != child:
                    return {
                        "cases": {
                            case: {
                                "status": "BLOCKED",
                                "reason": "Recovery route projection changed",
                            }
                            for case in lease.eligible_cases
                        },
                        "journal": str(journal),
                    }
            else:
                _atomic_write(route_plan_path, child, durable=True)
            browser = browser_factory(deepcopy(route))
            with _locked_browser(browser):
                url = browser.evaluate("location.href")
                if prepared["environment"] and not _in_environment(url, prepared["environment"]):
                    raise ExecutionError("Attached page is outside the authorized environment")
                inspector = DOMInspector(browser, prepared["identity_sources"])

                def inspect_checkpoint(*, checkpoint, context, sequence=None):
                    sources = inspector.identity_sources
                    binds_identity = (
                        context.get("identity") is not None
                        or checkpoint.get("identity_required")
                        or any(
                            checkpoint.get("uses", {}).get(key, 0)
                            for key in ("create", "create_scheme")
                        )
                        or bool(sequence and sequence.get("locked_url"))
                    )
                    if not binds_identity and "identity" not in checkpoint.get("observe", {}):
                        inspector.identity_sources = None
                    elif binds_identity and sources is not None and context.get("identity") is None:
                        checkpoint = deepcopy(checkpoint)
                        checkpoint.setdefault("observe", {}).setdefault("identity", sources)
                    try:
                        return inspector(checkpoint, context, sequence)
                    finally:
                        inspector.identity_sources = sources

                sequence_dir = routes_dir / (journal.stem + "-sequences")
                sequence_dir.mkdir(exist_ok=True)

                def sequence_journal(checkpoint, context):
                    return sequence_dir / (
                        hashlib.sha256(checkpoint["id"].encode()).hexdigest()[:20] + ".json"
                    )

                base_execute = sequence_executor(
                    browser,
                    inspect=inspect_checkpoint,
                    journal_factory=sequence_journal,
                    resolve_ambiguity=judge.resolve_ambiguity if judge else None,
                    wait_interval_ms=wait_interval_ms,
                    action_guard=operation_guard(browser, prepared["forbidden_operations"]),
                )
                semantic_cache = {}

                def semantic_context(context, outcome=None):
                    bindings = deepcopy(context.get("bindings", {}))
                    if outcome:
                        bindings.update(outcome.get("bindings", {}))
                    return {"inputs": context.get("inputs", {}), "bindings": bindings}

                def prime_semantics(checkpoint, context, outcome):
                    if judge is None or outcome.get("status") not in {None, "complete"}:
                        return
                    checks = [
                        check
                        for check in checkpoint.get("checks", [])
                        if check.get("kind") == "semantic"
                    ]
                    if not checks:
                        return
                    facts, meaning = outcome.get("facts", {}), semantic_context(context, outcome)
                    prepared_checks = [
                        {
                            "check_id": check["id"],
                            "expected": check["expected"],
                            "evidence": facts.get(check["actual"]),
                            "context": meaning,
                            "evidence_complete": check["actual"] in facts,
                        }
                        for check in checks
                    ]
                    try:
                        results = judge.judge_many(prepared_checks)
                        if len(results) != len(checks):
                            raise ExecutionError("Jev returned incomplete batch coverage")
                    except Exception as error:
                        results = [
                            {
                                "status": "REVIEW",
                                "reason": "Jev batch unavailable:" + type(error).__name__,
                            }
                            for _ in checks
                        ]
                    for check, verdict in zip(checks, results, strict=True):
                        key = (
                            check["id"],
                            plan_hash([check["expected"], facts.get(check["actual"]), meaning]),
                        )
                        semantic_cache[key] = {
                            **verdict,
                            "actual": deepcopy(facts.get(check["actual"])),
                        }

                def execute(*, checkpoint, context):
                    if prepared["environment"] and not context.get("expected_url"):
                        if not _in_environment(
                            browser.evaluate("location.href"), prepared["environment"]
                        ):
                            raise ExecutionError("Page left the authorized environment")
                    # Workflow journal is already armed. Persist global authorization before input.
                    lease.claim(checkpoint["id"], checkpoint.get("uses", {}))
                    outcome = base_execute(checkpoint=checkpoint, context=context)
                    prime_semantics(checkpoint, context, outcome)
                    return outcome

                def semantic(*, check, facts, context):
                    if judge is None:
                        return {
                            "status": "REVIEW",
                            "reason": "Jev semantic judgment is not configured",
                        }
                    observed = facts.get(check["actual"])
                    meaning = semantic_context(context)
                    key = (check["id"], plan_hash([check["expected"], observed, meaning]))
                    if key in semantic_cache:
                        return semantic_cache[key]
                    result = judge.judge(
                        check["expected"],
                        observed,
                        check_id=check["id"],
                        evidence_complete=check["actual"] in facts,
                        context=meaning,
                    )
                    return {**result, "actual": deepcopy(observed)}

                def notify(*, context, checkpoint, record, checks):
                    findings = {
                        key: value
                        for key, value in checks.items()
                        if isinstance(value, dict) and value.get("status") in {"FAIL", "REVIEW"}
                    }
                    if not findings:
                        return None
                    definitions = {check["id"]: check for check in checkpoint.get("checks", [])}
                    linked = [
                        case
                        for case in lease.eligible_cases
                        if set(case_map[case]["requires"]) & findings.keys()
                    ] or list(lease.eligible_cases)
                    identity = context.get("identity") or {}
                    scheme = {
                        "name": identity.get("name", ""),
                        "platform": identity.get("platform", ""),
                        "url": identity.get("url", ""),
                    }
                    if identity.get("object_id"):
                        scheme["id"] = identity["object_id"]
                    expected_values = {}
                    for key, verdict in findings.items():
                        definition = definitions[key]
                        value = verdict.get("expected", definition.get("expected"))
                        reference = definition.get("expected_ref")
                        if value is None and reference:
                            value = context.get("facts", {}).get(reference)
                            if value is None and reference.startswith("binding:"):
                                value = context.get("bindings", {}).get(
                                    reference[len("binding:") :]
                                )
                        expected_values[key] = value
                    problem = {
                        "route_id": route["id"],
                        "case_ids": linked,
                        "scheme": scheme,
                        "description": "\n".join(
                            f"{definitions[key].get('description', key)}：{value['status']}；"
                            f"{value.get('reason', '结果需要核查')}"
                            for key, value in findings.items()
                        )[:15000],
                        "expected": "\n".join(
                            f"{key}：{_display(expected_values[key])}" for key in findings
                        )[:15000],
                        "actual": "\n".join(
                            f"{key}：{_display(value.get('actual'))}"
                            for key, value in findings.items()
                        )[:15000],
                        "outcome": "FAIL"
                        if any(v["status"] == "FAIL" for v in findings.values())
                        else "REVIEW",
                    }
                    capture_identity = inspector.last_capture_identity
                    # No extra page_identity query; the necessary DOM read provided this identity.
                    if (
                        capture_identity is None
                        or not identity
                        or record.get("status") != "verified"
                    ):
                        issue = {
                            **problem,
                            "image_status": "missing",
                            "missing_reason": "fresh_identity_unavailable",
                            "image_path": None,
                        }
                        with result_lock:
                            text_issues.append(issue)
                        return {"issues": [issue]}
                    scopes = [
                        source.get("scope")
                        for source in checkpoint.get("observe", {}).get("facts", {}).values()
                        if isinstance(source, dict) and source.get("scope")
                    ]
                    selector = scopes[0] if len(set(scopes)) == 1 else None
                    try:
                        evidence = collector.collect(
                            problem,
                            lambda request: browser.capture_evidence(request, selector=selector),
                            expected_identity=capture_identity,
                        )
                        with result_lock:
                            records.append(evidence)
                        return {"issues": [evidence.to_dict()]}
                    except Exception as error:
                        issue = {
                            **problem,
                            "image_status": "missing",
                            "image_path": None,
                            "missing_reason": "capture_unavailable:" + type(error).__name__,
                        }
                        with result_lock:
                            text_issues.append(issue)
                        return {"issues": [issue]}

                def recovery(*, checkpoint, context, record):
                    claim_route_id = f"{namespace}/{route['id']}" if namespace else route["id"]
                    claimed = any(
                        item["route_id"] == claim_route_id
                        and item["checkpoint_id"] == checkpoint["id"]
                        for item in gate.claim_snapshot()["claims"]
                    )
                    if verify is not None and claimed:
                        outcome = verify(
                            route=deepcopy(route),
                            browser=browser,
                            checkpoint=checkpoint,
                            context=context,
                            record=record,
                        )
                        if (
                            isinstance(outcome, dict)
                            and outcome.get("committed") is True
                            and outcome.get("verified") is True
                        ):
                            prime_semantics(checkpoint, context, outcome)
                        return outcome
                    fresh = inspect_checkpoint(checkpoint=checkpoint, context=context)
                    return {**fresh, "committed": False, "verified": False}

                arguments = {
                    "execute": execute,
                    "journal": journal,
                    "semantic_evaluator": semantic,
                    "on_checkpoint": notify,
                }
                if resume and journal.exists():
                    runner = WorkflowRunner.resume(child, verify=recovery, **arguments)
                else:
                    runner = WorkflowRunner(child, run_id=metadata["run_id"], **arguments)
                state = runner.run()
                saved_route = state["routes"][route["id"]]
                return {
                    "cases": state["cases"],
                    "identity": saved_route["identity"],
                    "journal": str(journal),
                    "metrics": {"elapsed_ms": state["elapsed_ms"], "uses": state["uses"]},
                }

        scheduler = RouteScheduler(
            prepared["routes"],
            prepared["plan"]["cases"],
            route_callback,
            max_workers=workers,
            data_pool=pool,
            budget=gate,
        )
        result = scheduler.run()
        if owned_collector:
            collector.close(wait_ms=0)
        issues = text_issues + [record.to_dict() for record in records]
        for issue in issues:
            linked_cases = [
                result["cases"].get(key, {}).get("status") for key in issue.get("case_ids", [])
            ]
            if (
                issue.get("outcome") == "REVIEW"
                and linked_cases
                and all(status == "PASS" for status in linked_cases)
            ):
                issue["resolution"] = "后续只读核查已确认预期结果成立；保留原待确认记录"
        # Pending is an honest snapshot; refresh_report can adopt completed writes later without capture replay.
        result.update(
            {
                "run_id": metadata["run_id"],
                "plan_hash": prepared["plan_hash"],
                "issues": issues,
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 3),
                "global_budget_ledger": str(ledger_path),
                "output_dir": str(output),
            }
        )
        if judge is not None:
            result["judgments"] = judge.stats()
        _atomic_write(output / "results.json", result)
        _atomic_write(output / "issues.html", render_issue_list(issues, image_base="evidence"))
        return result
    finally:
        if owned_collector and collector is not None:
            collector.close(wait_ms=0)
        if owned_lock:
            lock_path.unlink(missing_ok=True)


def refresh_report(output_dir):
    """Nonblocking finalization from completed metadata; never captures or waits on a writer."""
    output = Path(output_dir).expanduser().absolute()
    result = _read_json(output / "results.json")
    for issue in result.get("issues", []):
        evidence_id = issue.get("evidence_id")
        if not isinstance(evidence_id, str) or not re.fullmatch(r"[0-9a-f]{32}", evidence_id):
            continue
        path = output / "evidence" / f"{evidence_id}.json"
        if not path.is_file() or path.is_symlink():
            continue
        actual = _read_json(path)
        if any(
            actual.get(key) != issue.get(key)
            for key in ("evidence_id", "route_id", "case_ids", "scheme")
        ):
            continue
        image_name = actual.get("image_path")
        if actual.get("image_status") == "saved":
            if (
                not isinstance(image_name, str)
                or Path(image_name).name != image_name
                or not (output / "evidence" / image_name).is_file()
                or (output / "evidence" / image_name).is_symlink()
            ):
                continue
        issue.update(actual)
    _atomic_write(output / "results.json", result)
    _atomic_write(
        output / "issues.html", render_issue_list(result.get("issues", []), image_base="evidence")
    )
    return result_summary(result)


def result_summary(result):
    """CLI-sized result; full observations and images remain on disk."""
    counts = {
        status: sum(case["status"] == status for case in result["cases"].values())
        for status in ("PASS", "FAIL", "REVIEW", "BLOCKED")
    }
    output = result["output_dir"]
    return {
        "status": result["status"],
        "case_counts": counts,
        "route_count": len(result["routes"]),
        "issue_count": len(result["issues"]),
        "elapsed_ms": result["elapsed_ms"],
        "budget": result.get("budget"),
        "judgments": result.get("judgments"),
        "results": str(Path(output) / "results.json"),
        "issue_list": str(Path(output) / "issues.html"),
    }
