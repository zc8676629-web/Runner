"""对已停止的独立运行执行受控源码迁移；保留首败、授权和已派发动作，不连接浏览器。"""

import argparse
import copy
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from .action_plans import verify_release
from .engine import Blocked, atomic_json, digest
from .release_compiler import compile_pinned_plan


def same_route_semantics(old_plan, new_plan):
    """只忽略代码来源与版本元数据；不允许更改步骤、输入、对象、断言或权限。"""

    def semantics(plan):
        value = copy.deepcopy(plan)
        value.pop("action_pin", None)
        value.pop("frontend_qualification_sources", None)
        if (
            old_plan.get("input_preparation") is None
            and new_plan.get("input_preparation", {}).get("strategy") == "plan_first"
        ):
            value.pop("input_preparation", None)
        for group in value.get("action_groups", []):
            group.pop("version", None)
        return value

    return semantics(old_plan) == semantics(new_plan)


def upgrade_public_entry(spec, release, new_release, version):
    """为未开始的路线编译入口恢复，确认业务动作、输入和额度完全相同。"""
    original = compile_pinned_plan(spec, release)
    if original.get("entry_guard"):
        return None
    updated_spec = {
        **spec, "action_version": version, "execution_policy": original.get("execution_policy"),
    }
    updated = compile_pinned_plan(updated_spec, new_release)
    if not updated.get("entry_guard"):
        return None
    without_entry = {key: value for key, value in updated.items() if key != "entry_guard"}
    if not same_route_semantics(original, without_entry):
        return None
    return updated_spec, updated


def operation_reservation_hash(out, plan, authorization):
    """核验完整源码迁移链后复用 CRUD 原预留；新路线仍使用当前计划指纹。

    只读取受控迁移归档，不修改授权或账本。归档缺失、链断裂或授权变化均拒绝，
    不能仅凭授权内一个可手填的 reservation 字段借用旧预留。
    """
    out = Path(out).resolve()
    current_hash = digest(plan)
    reason = "REPAIR_OPERATION_RESERVATION_PROVENANCE_MISMATCH"

    def read_record(path):
        try:
            value = json.loads(path.read_text())
        except (OSError, ValueError) as error:
            raise Blocked(reason) from error
        if not isinstance(value, dict):
            raise Blocked(reason)
        return value

    state = read_record(out / "state.json") if (out / "state.json").exists() else {}
    revisions = state.get("runtime_revisions", [])
    if "operation_reservation_hash" not in authorization and not revisions:
        return current_hash
    root_hash = authorization.get("operation_reservation_hash")
    if (
        not isinstance(root_hash, str)
        or not root_hash
        or not isinstance(revisions, list)
        or not revisions
        or state.get("plan_hash") != current_hash
        or digest(read_record(out / "plan.json")) != current_hash
    ):
        raise Blocked(reason)

    def auth_semantics(auth, expected_hash, *, original=False):
        if (
            auth.get("confirmed") is not True
            or auth.get("plan_hash") != expected_hash
            or auth.get("run_dir") != str(out)
            or auth.get("project_id", "example") != plan.get("project_id", "example")
            or any(
                key in auth and auth[key] != root_hash
                for key in ("creation_reservation_hash", "operation_reservation_hash")
            )
            or (not original and auth.get("operation_reservation_hash") != root_hash)
        ):
            raise Blocked("REPAIR_AUTHORIZATION_MISMATCH")
        return {
            key: value
            for key, value in auth.items()
            if key not in {"plan_hash", "creation_reservation_hash", "operation_reservation_hash"}
        }

    current_auth = auth_semantics(authorization, current_hash)
    expected_hash = root_hash
    original_plan = None
    for index, revision in enumerate(revisions):
        if (
            not isinstance(revision, dict)
            or revision.get("old_plan_hash") != expected_hash
            or not all(revision.get(key) for key in ("new_plan_hash", "cause", "evidence", "at"))
        ):
            raise Blocked(reason)
        archive = out / "repairs" / str(index + 1)
        old_plan = read_record(archive / "plan.json")
        old_state = read_record(archive / "state.json")
        old_auth = read_record(archive / "authorization.json")
        if (
            digest(old_plan) != expected_hash
            or old_state.get("plan_hash") != expected_hash
            or old_state.get("runtime_revisions", []) != revisions[:index]
        ):
            raise Blocked(reason)
        if auth_semantics(old_auth, expected_hash, original=index == 0) != current_auth:
            raise Blocked("REPAIR_AUTHORIZATION_CHANGED")
        if original_plan is None:
            original_plan = old_plan
        if not same_route_semantics(original_plan, old_plan):
            raise Blocked("REPAIR_CHANGES_PLAN_SEMANTICS")
        # 独立运行有 migration.json；队列迁移仅使用 state 中的修订链。
        migration = archive / "migration.json"
        if migration.exists() and read_record(migration) != revision:
            raise Blocked(reason)
        expected_hash = revision["new_plan_hash"]
    if expected_hash != current_hash:
        raise Blocked(reason)
    if not same_route_semantics(original_plan, plan):
        raise Blocked("REPAIR_CHANGES_PLAN_SEMANTICS")
    return root_hash


def migrate_entry_guard(record, old_plan, new_plan, previous_plans=()):
    """核对入口记录来源后迁移指纹，保留原导航回执及首次现场。"""
    if not isinstance(record, dict):
        raise Blocked("REPAIR_ENTRY_GUARD_INVALID")
    recorded_hash = record.get("plan_hash")
    if recorded_hash != digest(old_plan):
        # 兼容旧版迁移遗漏入口记录的情况；已有导航意图时不能推断其派发状态。
        if record.get("navigation_attempted") or not any(
            digest(plan) == recorded_hash and same_route_semantics(plan, old_plan)
            for plan in previous_plans
        ):
            raise Blocked("REPAIR_ENTRY_GUARD_PROVENANCE_MISMATCH")
    if not same_route_semantics(old_plan, new_plan):
        raise Blocked("REPAIR_CHANGES_PLAN_SEMANTICS")
    migrated = copy.deepcopy(record)
    migrated["plan_hash"] = digest(new_plan)
    return migrated


def repair_run(out, spec, release, authorization, *, cause, evidence):
    """仅迁移blocked且进程已退出的同路线；新版本正式资格仍由编译器独立检查。"""
    out, authorization = Path(out).resolve(), Path(authorization).resolve()
    if not cause or not evidence:
        raise Blocked("REPAIR_EVIDENCE_REQUIRED")
    old_plan = json.loads((out / "plan.json").read_text())
    state = json.loads((out / "state.json").read_text())
    auth = json.loads(authorization.read_text())
    if state.get("status") != "blocked" or state.get("plan_hash") != digest(old_plan):
        raise Blocked("REPAIR_REQUIRES_BLOCKED_SAME_PLAN")
    heartbeat = out / "execution-heartbeat.json"
    pid = json.loads(heartbeat.read_text()).get("pid") if heartbeat.exists() else None
    if pid:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            pass
        else:
            raise Blocked("CHILD_STILL_ALIVE")
    if (
        auth.get("confirmed") is not True
        or auth.get("plan_hash") != digest(old_plan)
        or auth.get("run_dir") != str(out)
        or auth.get("project_id", "example") != old_plan.get("project_id", "example")
    ):
        raise Blocked("REPAIR_AUTHORIZATION_MISMATCH")
    manifest = verify_release(release)
    source = copy.deepcopy(spec)
    source.update(
        action_version=manifest["version"],
        start_url=old_plan["start_url"],
        initial_identity=old_plan.get("initial_identity"),
        initial_bindings=old_plan.get("initial_bindings", {}),
    )
    new_plan = compile_pinned_plan(source, release)
    if not same_route_semantics(old_plan, new_plan):
        raise Blocked("REPAIR_CHANGES_PLAN_SEMANTICS")
    from .task_binding import execution_locks

    with execution_locks(Path(old_plan["execution_lock_dir"]), old_plan["environment"], None):
        if json.loads((out / "state.json").read_text()) != state:
            raise Blocked("REPAIR_STATE_CHANGED")
        if json.loads(authorization.read_text()) != auth:
            raise Blocked("REPAIR_AUTHORIZATION_CHANGED")
        archive = out / "repairs" / str(len(state.get("runtime_revisions", [])) + 1)
        archive.mkdir(parents=True, exist_ok=False)
        for name in ("plan.json", "state.json", "result.json"):
            if (out / name).exists():
                (archive / name).write_bytes((out / name).read_bytes())
        (archive / "authorization.json").write_bytes(authorization.read_bytes())
        revision = {
            "old_plan_hash": digest(old_plan),
            "new_plan_hash": digest(new_plan),
            "cause": cause,
            "evidence": evidence,
            "at": datetime.now(timezone.utc).isoformat(),
            "release": str(Path(release).resolve()),
        }
        state.setdefault("runtime_revisions", []).append(revision)
        state["plan_hash"] = digest(new_plan)
        auth.setdefault("creation_reservation_hash", digest(old_plan))
        auth.setdefault("operation_reservation_hash", digest(old_plan))
        auth["plan_hash"] = digest(new_plan)
        atomic_json(archive / "migration.json", revision)
        atomic_json(out / "plan.json", new_plan)
        atomic_json(out / "state.json", state)
        atomic_json(authorization, auth)
        return {
            "status": "RUNTIME_REPAIRED",
            "index": state["index"],
            "business_actions_replayed": 0,
        }


def main(argv=None):
    """公开独立运行迁移入口；不改业务输入、不访问页面、不重新授予额度。"""
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("run-dir", "spec", "release", "authorization", "cause", "evidence"):
        parser.add_argument("--" + key, required=True)
    args = parser.parse_args(argv)
    result = repair_run(
        args.run_dir,
        json.loads(Path(args.spec).read_text()),
        args.release,
        args.authorization,
        cause=args.cause,
        evidence=args.evidence,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
