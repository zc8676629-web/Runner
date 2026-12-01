"""校验任务内容、依赖、可领取条件和失败隔离策略。

发布内容附加摘要；独立任务能否继续必须有明确策略依据。"""

import hashlib
import json
from pathlib import Path

from .engine import digest

PAYLOAD_FIELDS = (
    "id",
    "project_id",
    "spec",
    "release",
    "authorization",
    "dependencies",
    "baseline_ref",
    "version",
)


def payload_hash(task):
    """计算发布任务的稳定摘要。"""
    return digest({key: task.get(key) for key in PAYLOAD_FIELDS})


def seal_payload(task):
    """为待发布任务写入内容摘要，供领取前重新核对。"""
    task["payload_hash_version"] = 2
    task["payload_hash"] = payload_hash(task)


def verify_payload(task):
    """检查完整任务内容未在发布后被修改。"""
    return task.get("payload_hash_version") != 2 or task.get("payload_hash") == payload_hash(task)


def dependency_cycle(tasks, start, path=()):
    """检测任务依赖环，避免任务永远等待彼此。"""
    if start in path:
        return True
    return any(
        dependency_cycle(tasks, dep, (*path, start))
        for dep in tasks.get(start, {}).get("dependencies", [])
        if dep in tasks
    )


def task_platform(task):
    """从已发布输入获取平台，供平台暂停规则判断。"""
    spec = task.get("spec", {})
    return (spec.get("inputs") or {}).get("platform") or (spec.get("initial_identity") or {}).get(
        "platform"
    )


def action_footprint(task):
    """读取固定计划实际涉及的 Action 集合，供暂停和隔离规则使用。"""
    calls = task.get("spec", {}).get("actions", [])
    ids = {call.get("action") for call in calls}
    if not task.get("release"):
        return ids
    root = Path(task["release"])
    raw = (root / "actions.json").read_bytes()
    expected = json.loads((root / "manifest.json").read_text())["files"]["actions.json"]
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("pinned_action_catalog_changed")
    registry = json.loads(raw)["actions"]
    platform = task_platform(task)

    def visit(action, path=()):
        if action in path or len(path) > 8:
            raise ValueError("action_composition_cycle")
        definition = registry.get(action)
        if not definition:
            raise ValueError("unknown_action")
        ids.add(action)
        if definition.get("kind") == "composite":
            members = definition.get("members", {}).get(platform)
            if not members:
                raise ValueError("unknown_composite_platform")
            for member in members:
                visit(member["action"], (*path, action))

    for call in calls:
        visit(call.get("action"))
    return ids


def eligibility(state, key, *, check_capacity=True):
    """检查任务依赖、暂停和失败范围，返回可领取性与原因。"""
    tasks = state["tasks"]
    task = tasks[key]
    if any(not verify_payload(item) for item in tasks.values()):
        return "invalid_payload"
    if task.get("status") != "ready":
        return "not_ready"
    if task.get("attempt_archive"):
        return "archived_attempt"
    if state.get("blocking_item"):
        return "global_block"
    running = sum(t.get("status") == "running" for t in tasks.values())
    capacity = len(state.get("parallel", {}).get("target_ids", [])) or 1
    if check_capacity and running >= capacity:
        return "running_task"

    def dependency_problem(node, path):
        if node in path:
            return "dependency_cycle"
        other = tasks.get(node)
        if other is None:
            return "missing_dependency"
        status = other.get("status")
        if status == "completed":
            return None
        if status == "blocked":
            return "blocked_dependency"
        if status in {"draft", "paused"}:
            return status + "_dependency"
        for dep in other.get("dependencies", []):
            problem = dependency_problem(dep, (*path, node))
            if problem:
                return problem
        return None

    problem = dependency_problem(key, ())
    if problem:
        return problem
    # Corruption in another branch must not allow an independent claim. Keep
    # each branch's own diagnostic above, so cycle/missing/blocked causes survive.
    if any(dep not in tasks for item in tasks.values() for dep in item.get("dependencies", [])):
        return "missing_dependency"
    if any(dependency_cycle(tasks, name) for name in tasks):
        return "dependency_cycle"
    holds = state.get("platform_holds", {})
    platform = task_platform(task)
    if holds and (platform in holds or not platform):
        return "platform_hold"
    held_actions = {
        action for hold in state.get("action_holds", {}).values() for action in hold["action_ids"]
    }
    if held_actions:
        try:
            if action_footprint(task) & held_actions:
                return "action_hold"
        except (OSError, ValueError, KeyError, TypeError):
            return "action_catalog_unverifiable"

    if not all(tasks[d].get("status") == "completed" for d in task.get("dependencies", [])):
        return "pending_dependency"
    return None


def validate_failure_policy(spec, plan, release):
    """校验新批次明确允许的失败隔离策略及证据，不替历史批次扩大继续执行范围。"""
    policy = spec.get("failure_policy")
    if policy is None:
        return
    if (
        set(policy) != {"scope", "category", "source"}
        or policy.get("scope") != "dependency"
        or policy.get("category") != "probe"
        or not isinstance(policy.get("source"), str)
        or not policy["source"].strip()
    ):
        raise ValueError("INVALID_QUEUE_FAILURE_POLICY")
    actions = json.loads((Path(release) / "actions.json").read_text())["actions"]
    if not plan["steps"] or any(
        step.get("op") != "wait"
        or step.get("after") != "inspected"
        or step.get("action_ref") != "inspect.conditions"
        or not step.get("assertions")
        or actions.get(step.get("action_ref"), {}).get("effects", {}).get("kind") != "read"
        for step in plan["steps"]
    ):
        raise ValueError("DEPENDENCY_PROBE_MUST_BE_READ_ONLY_INSPECTION")


def _unreconciled_action(record):
    return record.get("status") in {"armed", "dispatched", "uncertain"} or (
        record.get("status") not in {"verified", "skipped", "waiting"}
        and "receipt" in record
        and record["receipt"].get("dispatched") is not False
    )


def blocked_tab_release_is_proven(task, plan, *, reviewed_readonly=False):
    """识别在同一对象上、能够证实当前步骤未派发的局部阻塞。"""
    result = task.get("result") or {}
    details = result.get("failure_details") or {}
    step_id, index = details.get("step_id"), result.get("index")
    steps = plan["steps"]
    if (
        result.get("status") != "blocked"
        or details.get("error_type") != "Blocked"
        or not isinstance(step_id, str)
        or type(index) is not int
        or not 0 <= index < len(steps)
        or details.get("step_index") != index
        or steps[index]["id"] != step_id
    ):
        return False
    step = steps[index]
    identity = result.get("identity") or {}
    records = result.get("actions") or {}
    pending = records.get(step_id) or {}
    receipt = pending.get("receipt") or {}
    reason = result.get("reason")
    rejected_click = (
        step.get("op") == "click"
        and reason in {f"NO_ACTIONABLE_TARGET: {step_id}", f"GUARD_BLOCKED: {step_id}"}
        and pending.get("status") == "reobserving"
        and receipt.get("dispatched") is False
    )
    missing_before_dispatch = (
        step.get("op") == "click"
        and reason == f"NO_ACTIONABLE_TARGET: {step_id}"
        and pending.get("status") == "waiting"
        and "armed_at_ms" not in pending
        and "receipt" not in pending
        and "delivery" not in pending
    )
    readonly_timeout = (
        step.get("op") in {"wait", "hover"}
        and reason == f"TIMEOUT: {step_id}"
        and pending.get("status") == "waiting"
        and "armed_at_ms" not in pending
        and "receipt" not in pending
        and "delivery" not in pending
    )
    reviewed_terminal_click = (
        reviewed_readonly
        and index == len(steps) - 1
        and step.get("op") == "click"
        and reason == f"TIMEOUT: {step_id}"
        and pending.get("status") == "uncertain"
        and receipt.get("dispatched") is True
        and receipt.get("mode") == "native"
        and receipt.get("url") == identity.get("url")
        and all(
            prior.get("effects", {}).get("real_backend_write") is False
            and not prior.get("page_handoff")
            for prior in steps
        )
    )
    return (
        bool(identity.get("object_id") and identity.get("url"))
        and identity == plan.get("initial_identity") == task["spec"].get("initial_identity")
        and identity["url"] == plan.get("start_url") == result.get("latest_observed_url")
        and not result.get("last_identity_failure")
        and not result.get("page_handoffs")
        and not step.get("page_handoff")
        and (
            missing_before_dispatch
            or reviewed_terminal_click
            or (
                step.get("effects", {}).get("real_backend_write") is False
                and (rejected_click or readonly_timeout)
            )
        )
        and set(records) == {prior["id"] for prior in steps[: index + 1]}
        and all(
            records[prior["id"]].get("status") in {"verified", "skipped"} for prior in steps[:index]
        )
    )


def _confirmed_existing_action_timeout(state, task, result):
    """核验原租约下单个已派发的已有对象更新或本地下载。"""
    from .engine import Blocked
    from .operation_ledger import operation_units, operations_for_step
    from .task_binding import validate_binding

    parallel = state.get("parallel") or {}
    assignment = task.get("browser_assignment") or {}
    details = result.get("failure_details") or {}
    index = result.get("index")
    step_id = details.get("step_id")
    if (
        not isinstance(step_id, str)
        or result.get("reason") != "TIMEOUT: " + step_id
        or details.get("error_type") != "Blocked"
        or type(index) is not int
        or index < 0
        or details.get("step_index") != index
        or assignment.get("target_id") not in parallel.get("target_ids", [])
        or assignment.get("pool_id") != parallel.get("pool_id")
        or assignment.get("environment") != parallel.get("environment")
        or assignment.get("task_id") != task.get("id")
    ):
        return False
    records = result.get("actions") or {}
    record = records.get(step_id) or {}
    receipt = record.get("receipt") or {}
    identity = result.get("identity") or {}
    url = identity.get("url")
    if (
        record.get("status") != "uncertain"
        or receipt.get("dispatched") is not True
        or receipt.get("mode") != "native"
        or not identity.get("object_id")
        or not url
        or receipt.get("url") != url
        or result.get("latest_observed_url") != url
        or result.get("last_identity_failure")
        or any(key != step_id and _unreconciled_action(row) for key, row in records.items())
    ):
        return False
    armed, dispatched = record.get("armed_at_ms"), receipt.get("at")
    if (
        type(armed) not in (int, float)
        or type(dispatched) not in (int, float)
        or not (0 < armed <= dispatched)
    ):
        return False
    try:
        run_dir = Path(assignment["run_dir"])
        plan = json.loads((run_dir / "plan.json").read_text())
        binding = json.loads((run_dir / "task-binding.json").read_text())
        if binding != {**assignment, "plan_hash": result.get("plan_hash")}:
            return False
        validate_binding(binding, environment=parallel["environment"], run_dir=run_dir, plan=plan)
        step = plan["steps"][index]
        if not (
            result.get("project_id") == plan.get("project_id") == task.get("project_id")
            and plan.get("initial_identity")
            == task.get("spec", {}).get("initial_identity")
            == identity
            and plan.get("start_url") == url
            and plan.get("target_kind", "object") == "object"
            and step["id"] == step_id
            and step.get("op") == "click"
            and not step.get("page_handoff")
        ):
            return False
        operations = operations_for_step(step)
        if operations == ["update"] and operation_units(step) == 1:
            return "confirmed_existing_object_update_wait_timeout"
        if not operations and step.get("download"):
            from .downloads import validate_download

            validate_download(step, parallel["environment"])
            return "confirmed_native_download_wait_timeout"
        return False
    except (Blocked, OSError, ValueError, KeyError, TypeError, IndexError):
        return False


def failure_scope(state, task, result):
    """从已有任务结果确定失败影响的依赖范围和原因。"""
    if state.get("blocking_policy", "global") != "dependency_isolation":
        return "global", "legacy_global_policy"
    reason = str(result.get("reason", "")).upper()
    fatal = (
        "AUTH",
        "LOGIN",
        "SESSION",
        "CONNECTION",
        "DISCONNECT",
        "IDENTITY",
        "BINDING_CHANGED",
        "UNCERTAIN",
        "UNKNOWN_DELIVERY",
        "UNCONFIRMED",
        "QUEUE_",
        "PINNED_",
        "PLAN_CHANGED",
        "PROJECT_MISMATCH",
        "PROCESS_EXIT",
        "RUNNER_INTERRUPTED",
        "CHILD_",
        "USER_STOP",
        "PAYLOAD",
    )
    if any(marker in reason for marker in fatal):
        return "global", "fatal_control_or_identity_failure"
    records = list(result.get("actions", {}).values())
    if reason.startswith("TIMEOUT:"):
        known = _confirmed_existing_action_timeout(state, task, result)
        if known:
            return "dependency", known
    if any(_unreconciled_action(record) for record in records):
        return "global", "mutation_not_reconciled"
    if reason.startswith("TIMEOUT:"):
        if task.get("spec", {}).get("failure_policy", {}).get("category") == "probe":
            try:
                from .release_compiler import compile_pinned_plan as compile_plan

                plan = compile_plan(task["spec"], task["release"])
                validate_failure_policy(task["spec"], plan, task["release"])
            except Exception:  # noqa: BLE001 - no proof must retain global stop
                return "global", "probe_read_only_proof_not_valid"
            return "dependency", "validated_read_only_probe"
        pending = [
            record for record in records if record.get("status") not in {"verified", "skipped"}
        ]
        if pending and all(
            record.get("status") == "waiting"
            or record.get("status") == "reobserving"
            and (
                record.get("delivery") == "not_started"
                or record.get("receipt", {}).get("dispatched") is False
            )
            for record in pending
        ):
            return "dependency", "timeout_before_dispatch_or_read_only_wait"
        return "global", "timeout_without_safe_dispatch_proof"
    if reason.startswith(
        (
            "DATA_GAP:",
            "NO_ACTIONABLE_TARGET:",
            "JEV_UNRESOLVED:",
            "GUARD_BLOCKED:",
            "OBSERVATION_CONTRACT:",
            "PAGE_ERROR:",
            "PRODUCT_",
            "UNSUPPORTED_INTERACTIVE_BRANCH",
        )
    ):
        return "dependency", "known_branch_local_failure"
    return "global", "unknown_failure_default"


def diagnose(state):
    """把已有失败事实整理成有限诊断，不自行修改输入或产品结论。"""
    tasks = state["tasks"]
    result = {
        "running": [],
        "eligible": [],
        "drafts": [],
        "input_drafts": sorted(state.get("input_drafts", {})),
        "unreachable": [],
        "invalid_payloads": [],
        "held": [],
        "global_block": state.get("blocking_item"),
    }

    for key, task in tasks.items():
        if task["status"] not in {"ready", "running", "draft", "paused"}:
            continue
        if not verify_payload(task):
            result["invalid_payloads"].append(key)
        if task["status"] == "running":
            result["running"].append(key)
        elif task["status"] == "draft":
            result["drafts"].append(key)
        elif task["status"] == "ready":
            problem = eligibility(state, key)
            if problem:
                collection = (
                    "held" if problem in {"platform_hold", "action_hold"} else "unreachable"
                )
                result[collection].append({"id": key, "reason": problem})
            else:
                result["eligible"].append(key)
    return result
