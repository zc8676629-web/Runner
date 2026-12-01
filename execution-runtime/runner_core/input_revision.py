"""在首次创建派发之前受控修订固定输入，保留原任务、页面租约及首次失败。

仅重填已有表单中的本地字段；未知送达未经核清、存在业务对象或额度预留时拒绝。
"""

import copy
import json
from pathlib import Path

from .action_plans import verify_release
from .engine import Blocked, atomic_json, digest
from .operation_ledger import feedback_count, ppt_count, upload_budget_matches
from .queue_heartbeat import process_alive
from .queue_integrity import seal_payload
from .release_compiler import compile_pinned_plan


def _plan_structure(plan, choice_inputs):
    value = copy.deepcopy(plan)
    for key in ("inputs", "action_pin", "input_preparation", "frontend_qualification_sources"):
        value.pop(key, None)
    for step in value.get("steps", []):
        overrides = step.pop("input_overrides", {})
        key = choice_inputs.get(step["id"])
        if key:
            expected = overrides.get(key, plan["inputs"].get(key))
            for field in ("target", "fallback"):
                selector = step.get(field)
                if selector and selector.get("name") == expected:
                    selector["name"] = {"$input": key}
    for group in value.get("action_groups", []):
        group.pop("version", None)
    return value


def _no_reservations(out, auth, plan_hash):
    for grant_key, filename in (
        ("batch_grant", "creation-ledger.json"),
        ("operation_grant", "operation-ledger.json"),
    ):
        if not auth.get(grant_key):
            continue
        path = Path(auth[grant_key]).parent / filename
        if not path.exists():
            continue
        ledger = json.loads(path.read_text())
        reservations = ledger.get("reservations", {})
        if not isinstance(reservations, dict):
            raise Blocked("INPUT_REVISION_LEDGER_UNVERIFIABLE")
        for key, record in reservations.items():
            if (
                key == out.name
                or digest(str(out.resolve())) in key
                or record.get("plan_hash") == plan_hash
            ):
                raise Blocked("INPUT_REVISION_OPERATION_ALREADY_RESERVED")


def revise_unsubmitted(
    queue,
    task_id,
    new_spec,
    new_release,
    new_authorization,
    *,
    restart_step_id,
    locked_input_keys,
    cause,
    evidence,
):
    """核对未提交证据和固定字段后归档旧版，从原任务的本地字段填写步骤接续。

    不调用浏览器、预留额度或增加创建次数。返回修订后的同一任务，scope保持原样。
    """
    if not cause or not evidence or not locked_input_keys:
        raise Blocked("INPUT_REVISION_EVIDENCE_AND_LOCKS_REQUIRED")
    verify_release(new_release)
    with queue.locked() as state:
        task = state["tasks"][task_id]
        if task["status"] != "blocked":
            raise Blocked("INPUT_REVISION_REQUIRES_BLOCKED_TASK")
        if task.get("child_pid") and process_alive(task["child_pid"]):
            raise Blocked("CHILD_STILL_ALIVE")
        out = queue.root / "runs" / task_id
        old_plan = json.loads((out / "plan.json").read_text())
        runtime = json.loads((out / "state.json").read_text())
        old_auth = json.loads((out / "authorization.json").read_text())
        if runtime.get("plan_hash") != digest(old_plan) or runtime.get("identity"):
            raise Blocked("INPUT_REVISION_EXISTING_OBJECT_OR_PLAN_MISMATCH")
        steps = old_plan["steps"]
        created = [i for i, step in enumerate(steps) if step.get("after") == "created"]
        index = runtime.get("index")
        restart = next((i for i, step in enumerate(steps) if step["id"] == restart_step_id), None)
        if (
            not created
            or type(index) is not int
            or not 0 <= index < created[0]
            or restart is None
            or not 0 <= restart <= index
        ):
            raise Blocked("INPUT_REVISION_NOT_BEFORE_FIRST_CREATION")
        actions = runtime.get("actions", {})
        if any(steps[i]["id"] in actions for i in created):
            raise Blocked("INPUT_REVISION_CREATION_RECORD_EXISTS")
        from .projects import load_project

        adapter = load_project(queue.project_id).adapter
        choice_key = getattr(adapter, "unsubmitted_choice_input", lambda step: None)
        choice_inputs = {}
        for step in steps[restart : index + 1]:
            record = actions.get(step["id"], {})
            local_choice = choice_key(step) if step.get("op") == "click" else None
            if local_choice and record.get("status") == "waiting" and not record.get("armed_at_ms"):
                choice_inputs[step["id"]] = local_choice
            if (
                step.get("op") not in {"fill", "fill_batch"}
                and step["id"] not in choice_inputs
                or (step.get("effects") or {}).get("real_backend_write") is True
                or record.get("status") not in {"verified", "skipped", "waiting", "reobserving"}
            ):
                raise Blocked("INPUT_REVISION_RESTART_NOT_LOCAL_FILL")
        for record in actions.values():
            if record.get("status") in {"verified", "skipped"}:
                continue
            if (
                record.get("status") not in {"waiting", "reobserving"}
                or (record.get("armed_at_ms") and record.get("receipt", {}).get("dispatched") is not False)
                or record.get("delivery") not in {None, "not_started"}
                or "receipt" in record
                and record["receipt"].get("dispatched") is not False
            ):
                raise Blocked("INPUT_REVISION_DELIVERY_NOT_RECONCILED")
        spec = copy.deepcopy(new_spec)
        if spec.get("id", task_id) != task_id or spec.get("project_id", "example") != queue.project_id:
            raise Blocked("INPUT_REVISION_TASK_IDENTITY_CHANGED")
        for key in locked_input_keys:
            if (
                key not in old_plan["inputs"]
                or spec.get("inputs", {}).get(key) != old_plan["inputs"][key]
            ):
                raise Blocked("INPUT_REVISION_LOCKED_FIELD_CHANGED:" + key)
        spec["start_url"] = old_plan["start_url"]
        spec["initial_identity"] = old_plan.get("initial_identity")
        spec["initial_bindings"] = old_plan.get("initial_bindings", {})
        plan = compile_pinned_plan(spec, new_release)
        # 资格指纹来自冻结源码清单，与pin同属版本元信息；先逐项核真再排除比较。
        from .qualification import qualification_payloads

        for candidate, release in ((old_plan, task["release"]), (plan, new_release)):
            sources = candidate.get("frontend_qualification_sources")
            if sources is not None:
                expected = qualification_payloads(verify_release(release), queue.project_id)[
                    "qualification_sources"
                ]
                if sources != expected:
                    raise Blocked("INPUT_REVISION_QUALIFICATION_PIN_MISMATCH")
        if _plan_structure(old_plan, choice_inputs) != _plan_structure(plan, choice_inputs):
            raise Blocked("INPUT_REVISION_CHANGES_ACTION_SEMANTICS")
        for old_step, new_step in zip(steps, plan["steps"]):
            old_overrides = old_step.get("input_overrides", {})
            new_overrides = new_step.get("input_overrides", {})
            if set(old_overrides) != set(new_overrides):
                raise Blocked("INPUT_REVISION_OVERRIDE_KEYS_CHANGED")
            for key in locked_input_keys:
                if new_overrides.get(key, plan["inputs"].get(key)) != old_overrides.get(
                    key, old_plan["inputs"].get(key)
                ):
                    raise Blocked("INPUT_REVISION_LOCKED_OVERRIDE_CHANGED:" + key)
            for key, value in new_overrides.items():
                if value != old_overrides.get(key) and value != plan["inputs"].get(key):
                    raise Blocked("INPUT_REVISION_OVERRIDE_NOT_FIXED_INPUT:" + key)
        auth = copy.deepcopy(new_authorization)
        if (
            auth.get("confirmed") is not True
            or auth.get("project_id", "example") != queue.project_id
            or auth.get("create_limit") != len(created)
            or auth.get("ppt_limit") != ppt_count(plan)
            or auth.get("feedback_limit", 0) != feedback_count(plan)
            or not upload_budget_matches(plan, auth)
            or any(
                auth.get(key) != old_auth.get(key)
                for key in (
                    "create_limit",
                    "ppt_limit",
                    "feedback_limit",
                    "batch_grant",
                    "operation_grant",
                )
            )
        ):
            raise Blocked("INPUT_REVISION_AUTHORIZATION_CHANGED_OR_INSUFFICIENT")
        _no_reservations(out, old_auth, digest(old_plan))
        _no_reservations(out, auth, digest(plan))
        entry_path = out / "entry-guard.json"
        entry = json.loads(entry_path.read_text()) if entry_path.exists() else None
        if entry is not None and entry.get("plan_hash") != digest(old_plan):
            raise Blocked("INPUT_REVISION_ENTRY_GUARD_PROVENANCE_MISMATCH")
        archive = out / "input-revisions" / str(len(task.get("input_revisions", [])) + 1)
        archive.mkdir(parents=True, exist_ok=False)
        for name in (
            "plan.json",
            "state.json",
            "authorization.json",
            "result.json",
            "task-binding.json",
            "entry-guard.json",
        ):
            if (out / name).exists():
                (archive / name).write_bytes((out / name).read_bytes())
        atomic_json(archive / "spec.json", task["spec"])
        revision = {
            "cause": cause,
            "evidence": evidence,
            "archive": str(archive),
            "old_plan_hash": digest(old_plan),
            "new_plan_hash": digest(plan),
            "restart_step_id": restart_step_id,
            "locked_input_keys": list(locked_input_keys),
        }
        for step in steps[restart : index + 1]:
            actions.pop(step["id"], None)
        runtime.setdefault("input_revisions", []).append(copy.deepcopy(revision))
        runtime.update(plan_hash=digest(plan), index=restart, status="ready")
        # reason/failure_details是首次失败证据，保留在state及归档；Engine会按新index继续。
        auth.update(plan_hash=digest(plan), run_dir=str(out.resolve()))
        atomic_json(out / "plan.json", plan)
        atomic_json(out / "state.json", runtime)
        atomic_json(out / "authorization.json", auth)
        if entry is not None:
            atomic_json(entry_path, {**entry, "plan_hash": digest(plan)})
        if (out / "task-binding.json").exists():
            binding = json.loads((out / "task-binding.json").read_text())
            binding["plan_hash"] = digest(plan)
            atomic_json(out / "task-binding.json", binding)
        task.setdefault("input_revisions", []).append(revision)
        task.update(
            spec=spec,
            release=str(Path(new_release).resolve()),
            authorization=copy.deepcopy(new_authorization),
            version=task.get("version", 1) + 1,
            status="ready",
        )
        seal_payload(task)
        from .task_queue import clear_global_block

        clear_global_block(state, task_id)
        (out / "STOP").unlink(missing_ok=True)
        return copy.deepcopy(task)
