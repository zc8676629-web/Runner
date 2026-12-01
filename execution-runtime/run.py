"""单任务启动入口：校验计划与授权、占用环境锁、运行 Engine 并输出最终结果。

仅复用已有浏览器工作进程；新任务必须使用固定 Action 版本，预检模式不接触浏览器。"""

import argparse
import json
import os
import sys
import time as time  # compatibility for existing callers that patch run.time
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

from engine import Blocked, Engine, atomic_json, digest
from runner_core.browser import ExistingSession, page_binding_matches
from runner_core.validation import validate as validate

ROOT = Path(__file__).resolve().parent
EXECUTION_LOCK_TIMEOUT_S = 60


def request_blocked_screenshot(plan, adapter, out, details):
    """保留错误文字证据；明确关闭图片时由调用方按需另行截图。"""
    mode = (plan.get("evidence_policy") or {}).get("screenshots")
    if mode == "workbench":
        # 逐步策略已在 Engine 的退出路径捕获阻塞现场，避免相互抢占同一截图队列。
        return
    if mode == "off":
        return
    from evidence import request_screenshot

    state = json.loads((out / "state.json").read_text()) if (out / "state.json").exists() else {}
    expected_url = (
        state.get("identity", {}).get("url")
        if state.get("identity")
        else state.get("latest_observed_url", plan["start_url"])
    )
    if not expected_url.startswith(plan["environment"]):
        expected_url = plan["start_url"]
    request_screenshot(adapter, out, details, expected_url)


def controlled_child_resume(plan, prior, connection_state):
    """仅凭本计划已验证履历与当前worker完整页面族，允许在既有child接续。

    稳定对象地址可能不同于当前页面地址，以最新观察为准。
    这里不接纳新身份；下一步仍由Engine核验原state身份与受控交接证明。
    """
    if (
        prior.get("plan_hash") != digest(plan)
        or prior.get("project_id", "example") != plan.get("project_id", "example")
        or not prior.get("identity")
        or not any(step.get("page_handoff") for step in plan.get("steps", []))
    ):
        return False
    page_url = connection_state.get("page_url")
    if not page_url or prior.get("latest_observed_url") != page_url:
        return False
    binding = connection_state.get("page_binding")
    if (
        not isinstance(binding, dict)
        or binding.get("url") != page_url
        or binding.get("active_target_id") == binding.get("root_target_id")
    ):
        return False
    index = prior.get("index")
    steps = plan.get("steps", [])
    if type(index) is not int or not 0 <= index <= len(steps):
        return False
    count = index + int(
        index < len(steps)
        and prior.get("actions", {}).get(steps[index]["id"], {}).get("status") == "verified"
    )
    saved = None
    for step in reversed(steps[:count]):
        if prior.get("actions", {}).get(step["id"], {}).get("status") == "verified":
            saved = prior.get("identity_by_step", {}).get(step["id"], {}).get("page_binding")
            break
    if not page_binding_matches(saved, binding):
        return False
    last = binding.get("last_handoff")
    if not isinstance(last, dict) or any(
        not isinstance(last.get(key), str) or not last[key]
        for key in ("intent_id", "command_id", "handoff_id")
    ):
        return False
    fields = (
        "status",
        "handoff_id",
        "command_id",
        "intent_id",
        "source_target_id",
        "target_id",
        "url",
    )
    for event in prior.get("page_handoffs", []):
        if (
            isinstance(event, dict)
            and all(event.get(key) == last.get(key) for key in fields)
            and event.get("target_id") == binding.get("active_target_id")
            and event.get("root_target_id") == binding.get("root_target_id")
            and prior.get("actions", {}).get(event.get("step_id"), {}).get("status") == "verified"
        ):
            from runner_core.page_handoff import verified_handoff

            source_step = next((step for step in steps if step["id"] == event.get("step_id")), None)
            if source_step and verified_handoff(
                plan,
                source_step,
                prior["actions"][source_step["id"]],
                {"page_binding": binding, "url": page_url},
            ):
                return True
    return False


def main():
    """解析参数并执行单任务；先校验版本和额度，再占锁、运行和汇总。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", required=True)
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--session-file", default="/tmp/runner_session.json")
    parser.add_argument("--authorization")
    parser.add_argument("--task-binding", help="队列派发的固定标签租约文件")
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    plan = json.loads(Path(args.plan).read_text())
    validate(plan)
    from runner_core.projects import load_project

    project = load_project(plan.get("project_id", "example"))
    if plan.get("action_pin"):
        from action_plans import verify_release

        manifest = verify_release(ROOT)
        if digest(manifest) != plan["action_pin"]["release_manifest_hash"]:
            raise Blocked("PLAN_RUNTIME_PIN_MISMATCH")
    if args.check_only:
        from frontend_gate import require_ready

        ready, readiness_reason = None, None
        if plan.get("case_ids"):
            try:
                require_ready(
                    plan, readiness_base=project.workspace, workspace_root=project.workspace
                )
                from runner_core.case_catalog import verify_catalog

                verify_catalog(plan)
                ready = True
            except Blocked as error:
                ready, readiness_reason = False, str(error)
        print(
            json.dumps(
                {
                    "status": "STRUCTURE_VALID",
                    "project_id": plan.get("project_id", "example"),
                    "steps": len(plan["steps"]),
                    "browser_calls": 0,
                    "model_calls": 0,
                    "plan_hash": digest(plan),
                    "formal_execution_ready": ready,
                    "readiness_reason": readiness_reason,
                }
            )
        )
        return
    from frontend_gate import require_ready
    from runner_core.jev_environment import preflight_plan

    preflight_plan(plan)  # local dependencies/key only; zero model requests
    require_ready(
        plan, readiness_base=project.workspace, workspace_root=project.workspace
    )  # before browser access, authorization reservation or input
    from runner_core.case_catalog import verify_catalog

    verify_catalog(plan)
    out = Path(args.run_dir)
    if not plan.get("action_pin") and not (out / "state.json").exists():
        raise Blocked("NEW_ROUTE_REQUIRES_PINNED_ACTION_PLAN")
    out.mkdir(parents=True, exist_ok=True)
    lock_dir = Path(plan.get("execution_lock_dir", ROOT / "locks"))
    from runner_core.task_binding import execution_locks, load_binding

    binding = load_binding(args.task_binding, plan=plan, run_dir=out) if args.task_binding else None
    # 不接受从外层终端继承另一个任务的scope；只有显式绑定文件可启用并行。
    os.environ.pop("RUNNER_TASK_BINDING_FILE", None)
    if binding:
        os.environ["RUNNER_TASK_BINDING_FILE"] = str(Path(args.task_binding).resolve())
    locks = ExitStack()
    try:
        locks.enter_context(
            execution_locks(
                lock_dir, plan["environment"], binding, timeout_s=EXECUTION_LOCK_TIMEOUT_S
            )
        )
    except Blocked as error:
        locks.close()
        if not str(error).startswith("EXECUTION_LOCK_WAIT_TIMEOUT: "):
            raise
        result = {
            "status": "blocked",
            "reason": str(error),
            "preflight_blocked": True,
            "block_category": "executor",
            "executor_stage": "execution_lock",
            "wait_timeout_s": EXECUTION_LOCK_TIMEOUT_S,
            "plan_hash": digest(plan),
            "browser_mutations": 0,
            "business_mutations": 0,
            "model_calls": 0,
        }
        atomic_json(out / "result.json", result)
        print(json.dumps(result))
        return 1
    with locks:
        auth = json.loads(Path(args.authorization).read_text()) if args.authorization else {}
        project.validate_authorization_environment(plan, auth)
        # 授权绑定当前计划、产品和运行目录，不能拿旧单方案授权再开一轮。
        if (
            auth.get("confirmed") is not True
            or auth.get("project_id", "example") != plan.get("project_id", "example")
            or auth.get("plan_hash") != digest(plan)
            or auth.get("run_dir") != str(out.resolve())
        ):
            raise Blocked("FRESH_ROUTE_BOUND_AUTHORIZATION_REQUIRED")
        from runner_core.window_display import require_window_permission

        window_permission = require_window_permission(plan, auth.get("window_display_permission"))
        from runner_core.operation_ledger import (
            OperationLedger,
            feedback_count,
            operation_counts,
            operation_units,
            operations_for_step,
            ppt_count,
            upload_budget_matches,
            upload_count,
        )

        create_count = sum(step["after"] == "created" for step in plan["steps"])
        ppt_submissions = ppt_count(plan)
        feedback_submissions = feedback_count(plan)
        upload_submissions = upload_count(plan)
        if (
            create_count > 1
            or auth.get("create_limit") != create_count
            or auth.get("ppt_limit") != ppt_submissions
            or auth.get("feedback_limit", 0) != feedback_submissions
            or not upload_budget_matches(plan, auth)
        ):
            raise Blocked("AUTHORIZATION_BUDGET_MISMATCH")
        generic_counts = {
            name: count
            for name, count in operation_counts(plan).items()
            if name in {"create", "update", "delete"} and count
        }
        operation_ledger = None
        if ppt_submissions or feedback_submissions or upload_submissions or generic_counts:
            operation_grant_path = Path(auth.get("operation_grant", ""))
            if not operation_grant_path.is_file():
                raise Blocked(
                    "OPERATION_GRANT_REQUIRED"
                    if generic_counts
                    else "UPLOAD_OPERATION_GRANT_REQUIRED"
                    if upload_submissions
                    else "PPT_OPERATION_GRANT_REQUIRED"
                )
            operation_grant = json.loads(operation_grant_path.read_text())
            if operation_grant.get("project_id") != plan.get("project_id", "example"):
                raise Blocked("OPERATION_PROJECT_MISMATCH")
            operation_ledger = OperationLedger(
                operation_grant_path.parent / "operation-ledger.json", operation_grant
            )
            if upload_submissions and (
                type(operation_grant["limits"].get("upload")) is not int
                or operation_grant["limits"]["upload"] < upload_submissions
            ):
                raise Blocked("UPLOAD_OPERATION_BUDGET_MISMATCH")
            for operation, required in generic_counts.items():
                if operation_grant["limits"].get(operation, 0) < required:
                    raise Blocked("OPERATION_BUDGET_MISMATCH: " + operation)

        saved_plan = out / "plan.json"
        if saved_plan.exists():
            if digest(json.loads(saved_plan.read_text())) != digest(plan):
                raise Blocked("SAVED_PLAN_MISMATCH")
        else:
            atomic_json(saved_plan, plan)

        crud_reservation_hash = digest(plan)
        if generic_counts or any(step.get("download") for step in plan["steps"]):
            from runner_core.runtime_repair import operation_reservation_hash

            crud_reservation_hash = operation_reservation_hash(out, plan, auth)

        def emit(event, **details):
            from runner_core.event_scope import is_creation_step, parent_event_step

            owned_step = parent_event_step(plan, event, details)
            if event == "action_armed" and operation_ledger and owned_step:
                step = owned_step
                operations = operations_for_step(step)
                reservations = []
                for operation in operations:
                    current = json.loads((out / "state.json").read_text())
                    identity = current.get("identity")
                    if operation == "upload" and not identity:
                        # 上传可能早于业务对象创建；只绑定真实观察到的页面，不编造对象 ID。
                        url = current.get("latest_observed_url")
                        if not url:
                            raise Blocked("UPLOAD_OBSERVED_PAGE_IDENTITY_REQUIRED")
                        identity = {"url": url, "project_id": plan.get("project_id", "example")}
                    key = out.name + ":" + step["id"]
                    if operation in {"upload", "create", "update", "delete"}:
                        # 不同目录的同名运行也各自占用次数，恢复同一目录则复用预留。
                        key = operation + ":" + digest(str(out.resolve())) + ":" + step["id"]
                    reservations.append(
                        {
                            "operation": operation,
                            "key": key,
                            "plan_hash": crud_reservation_hash
                            if operation in {"create", "update", "delete"}
                            else auth.get("operation_reservation_hash", digest(plan)),
                            "identity": identity,
                            **(
                                {"units": operation_units(step)}
                                if operation in {"create", "update", "delete"}
                                else {}
                            ),
                        }
                    )
                if len(reservations) == 1:
                    operation_ledger.reserve(**reservations[0])
                elif reservations:
                    operation_ledger.reserve_many(reservations)
            if auth.get("batch_grant") and event == "action_armed" and is_creation_step(owned_step):
                from batch_ledger import BatchLedger

                grant_path = Path(auth["batch_grant"])
                grant = json.loads(grant_path.read_text())
                if grant.get("project_id", "example") != plan.get("project_id", "example"):
                    raise Blocked("BATCH_GRANT_PROJECT_MISMATCH")
                BatchLedger(grant_path.parent / "creation-ledger.json", grant).reserve(
                    out.name, auth.get("creation_reservation_hash", digest(plan))
                )
            with (out / "events.jsonl").open("a", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        {
                            "at": datetime.now().astimezone().isoformat(),
                            "project_id": plan.get("project_id", "example"),
                            "event": event,
                            **details,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
            if (
                auth.get("batch_grant")
                and event == "step_verified"
                and is_creation_step(owned_step)
            ):
                from batch_ledger import BatchLedger

                state = json.loads((out / "state.json").read_text())
                if state.get("identity"):
                    grant_path = Path(auth["batch_grant"])
                    BatchLedger(
                        grant_path.parent / "creation-ledger.json",
                        json.loads(grant_path.read_text()),
                    ).bind(out.name, state["identity"])
            if event == "blocked" and "adapter" in locals_for_evidence:
                request_blocked_screenshot(plan, locals_for_evidence["adapter"], out, details)

        def judge(**kwargs):
            sys.path.insert(0, str(Path(plan["jev_project"]).resolve()))
            from runner_core.target_judgment import select_target

            return select_target(**kwargs, emit=emit)

        def judge_block(**kwargs):
            from runner_core.target_judgment import review_block

            return review_block(**kwargs, emit=emit, jev_project=plan.get("jev_project"))

        locals_for_evidence = {}
        adapter = ExistingSession(plan, args.session_file)
        adapter.download_intent_plan_hash = crud_reservation_hash
        adapter.window_display_permission = window_permission
        adapter.run_dir = out
        adapter.judge = judge
        adapter.emit = emit
        locals_for_evidence["adapter"] = adapter
        from runner_core.action_plans import runtime_diagnostic_hashes

        emit(
            "program_started",
            plan_hash=digest(plan),
            runtime_hashes=runtime_diagnostic_hashes(plan.get("project_id", "example")),
        )
        try:
            connection_state = adapter.preflight()
            same_tab_policy = getattr(adapter.project.adapter, "uses_same_tab_navigation", None)
            same_tab_route = bool(same_tab_policy and same_tab_policy(plan))
            if same_tab_route and not adapter.execution_target_id:
                raise Blocked("SAME_TAB_ORIGINAL_TARGET_REQUIRED")
            prior = (
                json.loads((out / "state.json").read_text())
                if (out / "state.json").exists()
                else {}
            )
            index = prior.get("index", -1)
            steps = plan["steps"]
            same_tab_resume = same_tab_route and adapter.same_tab_resume(
                prior, connection_state["page_url"]
            )
            pending_creation = (
                prior.get("plan_hash") == digest(plan)
                and 0 <= index < len(steps)
                and (steps[index].get("after") == "created" or steps[index].get("page_handoff"))
                and prior.get("actions", {}).get(steps[index]["id"], {}).get("status")
                in {"armed", "dispatched", "uncertain"}
                and connection_state["page_url"].startswith(plan["environment"])
            )
            if not (
                same_tab_resume
                or pending_creation
                or controlled_child_resume(plan, prior, connection_state)
            ):
                entry_index = index if prior.get("plan_hash") == digest(plan) and index >= 0 else 0
                adapter.navigation_entry_step = (
                    steps[entry_index] if entry_index < len(steps) else None
                )
                entry_url = connection_state["page_url"]
                if plan.get("entry_guard"):
                    from runner_core.entry_guard import ensure_entry_ready

                    adapter.entry_page_binding = connection_state.get("page_binding")
                    entry = ensure_entry_ready(adapter, entry_url, out, prior)
                    if entry is not None:
                        emit("entry_guard_finished", **entry)
                        entry_url = entry.get("last_observation", {}).get("url") or entry_url
                adapter.ensure_bound_page(entry_url)
                if getattr(adapter, "last_navigation", None):
                    emit("reference_navigation", **adapter.last_navigation)
        except Exception as error:
            navigation = getattr(adapter, "reference_navigation_attempt", None)
            entry_navigation = getattr(adapter, "entry_guard_attempt", {})
            entry_dispatched = entry_navigation.get("receipt", {}).get("dispatched")
            result = {
                "status": "blocked",
                "reason": str(error) if isinstance(error, Blocked) else "SESSION_NOT_AVAILABLE",
                "preflight_blocked": True,
                "error_type": type(error).__name__,
                "browser_mutations": (
                    None
                    if entry_navigation.get("navigation_attempted") and entry_dispatched is None
                    else int(
                        entry_dispatched is True
                        or bool(navigation and navigation.get("receipt", {}).get("dispatched"))
                    )
                ),
                "business_mutations": 0,
                "reference_navigation_attempt": navigation,
                "entry_navigation_attempt": entry_navigation or None,
                "model_calls": 0,
            }
            atomic_json(out / "result.json", result)
            emit("blocked_before_start", **result)
            print(json.dumps(result))
            return 1
        engine = Engine(
            plan,
            adapter,
            judge,
            out / "state.json",
            stop_requested=lambda: (out / "STOP").exists(),
            emit=emit,
            hooks=adapter.project.adapter,
            block_judge=judge_block,
        )
        if not engine.path.exists() and plan.get("initial_identity"):
            engine.state["identity"] = plan["initial_identity"]
            engine.state["bindings"] = plan.get("initial_bindings", {})
            if same_tab_route:
                engine.state["same_tab_target_id"] = adapter.execution_target_id
            engine.save()
        try:
            result = engine.run()
        except Exception:
            failed_index = engine.state["index"]
            failed_step = plan["steps"][failed_index] if 0 <= failed_index < len(plan["steps"]) else {}
            failure_step_id = engine.state.get("failure_details", {}).get("step_id")
            if failed_step.get("download") and failure_step_id == failed_step["id"]:
                from runner_core.downloads import release_unmatched_download_capture

                try:
                    cleanup = release_unmatched_download_capture(adapter, failed_step)
                except Exception as error:
                    cleanup = {"status": "release_unavailable", "error_type": type(error).__name__}
                if cleanup is not None:
                    engine.state.setdefault("actions", {}).setdefault(failed_step["id"], {})[
                        "download_listener_cleanup"
                    ] = cleanup
                    engine.save()
            atomic_json(out / "result.json", engine.state)
            from execution_report import write_report

            write_report(out)
            print(
                json.dumps(
                    {
                        "status": "blocked",
                        "reason": engine.state.get("reason"),
                        "block_review": engine.state.get("block_review"),
                        "project_id": plan.get("project_id", "example"),
                        "step_index": engine.state["index"],
                    },
                    ensure_ascii=False,
                )
            )
            return 1
        finally:
            if any(step.get("named_preview") for step in plan.get("steps", [])):
                try:
                    cleanup = adapter.close_named_preview()
                except Exception as error:
                    cleanup = {
                        "error_type": type(error).__name__,
                        "reason": str(error),
                        "retained_owned_child": True,
                        "restored": False,
                    }
                engine.state["named_preview_cleanup"] = cleanup
                if cleanup.get("retained_owned_child") or cleanup.get("restored") is not True:
                    if engine.state.get("status") == "completed":
                        engine.state.update(
                            status="blocked", reason="NAMED_PREVIEW_CLEANUP_PENDING"
                        )
                engine.save()
        if plan.get("managed_origin_tab"):
            try:
                result["managed_origin_cleanup"] = adapter.close_origin_tab()
            except Exception as error:
                result["managed_origin_cleanup"] = {
                    "status": "blocked",
                    "reason": type(error).__name__,
                    "business_steps_completed": True,
                }
                result["status"] = "blocked"
                atomic_json(out / "result.json", result)
                emit("managed_origin_cleanup_blocked", **result["managed_origin_cleanup"])
                print(json.dumps({"status": "blocked", "reason": "MANAGED_ORIGIN_CLEANUP_PENDING"}))
                return 1
        if plan.get("browser_policy", {}).get("close_owned_children") and result.get(
            "page_handoffs"
        ):
            try:
                result["browser_cleanup"] = adapter.close_owned_children(result, out)
                emit("owned_page_cleanup_completed", **result["browser_cleanup"])
            except Exception as error:
                result["browser_cleanup"] = {
                    "status": "blocked",
                    "reason": str(error) if isinstance(error, Blocked) else type(error).__name__,
                    "business_steps_completed": True,
                }
                atomic_json(out / "result.json", result)
                emit("owned_page_cleanup_blocked", **result["browser_cleanup"])
                print(json.dumps({"status": "blocked", "reason": "OWNED_PAGE_CLEANUP_PENDING"}))
                return 1
        atomic_json(out / "result.json", result)
        if plan.get("auxiliary_review") and not plan.get("input_preparation"):
            from runner_core.auxiliary_hook import start_review

            start_review(plan, result, out)
        from execution_report import write_report

        write_report(out)
        # 复用已有方案的只读路线也带身份，并可能关联同一批授权；
        # 只有包含真实创建步骤的路线才拥有本轮创建预留。
        # 创建记录丢失时必须在 bind 明确失败，不能用条件分支吞掉账本异常。
        if create_count == 1 and auth.get("batch_grant") and result.get("identity"):
            from batch_ledger import BatchLedger

            grant_path = Path(auth["batch_grant"])
            grant = json.loads(grant_path.read_text())
            BatchLedger(grant_path.parent / "creation-ledger.json", grant).bind(
                out.name, result["identity"]
            )
        print(
            json.dumps(
                {"status": result["status"], "identity": result.get("identity")},
                ensure_ascii=False,
            )
        )


if __name__ == "__main__":
    sys.exit(main() or 0)
