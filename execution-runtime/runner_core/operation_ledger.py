"""记录已声明业务写入、PPT、反馈及原生文件上传的授权额度。

有副作用的操作先持久化预留；提交结果未知时仍计数，避免重试透支或重复提交。"""

import fcntl
import json
from pathlib import Path

from .engine import Blocked, atomic_json


def ppt_count(plan):
    """统计计划中真实 PPT 提交动作数，供授权次数校验。"""
    return sum(
        s.get("action_ref") == "ppt.submit-generation" and s.get("after") == "ppt_requested"
        for s in plan["steps"]
    )


def feedback_count(plan):
    """统计反馈提交次数，避免查看动作占用额度。"""
    return sum(
        s.get("action_ref") == "feedback.submit-once" and s.get("after") == "feedback_recorded"
        for s in plan["steps"]
    )


def upload_count(plan):
    """一次文件选择算一次上传动作，多文件不拆分次数，产品解析另行核查。"""
    return sum(step.get("op") == "upload" or click_uploads_file(step) for step in plan["steps"])


def click_uploads_file(step):
    """原生重传按钮可沿用已选文件；必须显式声明文件意图及全部副作用。"""
    effects = step.get("effects") or {}
    if "uploads_file" not in effects:
        return False
    if (
        effects["uploads_file"] is not True
        or step.get("op") != "click"
        or effects.get("real_backend_write") is not True
        or effects.get("operation") not in {"create", "update"}
        or step.get("allow_preexisting") is not False
        or step.get("page_handoff")
    ):
        raise Blocked("INVALID_CLICK_UPLOAD_DECLARATION")
    from .uploads import validate_upload

    try:
        validate_upload(step)
    except (TypeError, ValueError) as exc:
        raise Blocked("CLICK_UPLOAD_FILE_INTENT_REQUIRED") from exc
    return True


def operations_for_step(step):
    """返回一次原生派发必须同时预留的额度，不把上传和创建互相替代。"""
    primary = operation_for_step(step)
    return ([primary] if primary else []) + (["upload"] if click_uploads_file(step) else [])


def operation_units(step):
    """显式批量写入按声明的真实创建/更新/删除数量计数，旧动作默认一次。

    数量只能在已展开的固定步骤中给出整数，不能借此修改旧PPT、反馈或文件选择口径。
    """
    effects = step.get("effects") or {}
    if "operation_units" not in effects:
        return 1
    units = effects["operation_units"]
    if (
        type(units) is not int
        or not 1 <= units <= 1000
        or operation_for_step(step) not in {"create", "update", "delete"}
        or step.get("allow_preexisting") is not False
    ):
        raise Blocked("INVALID_OPERATION_UNITS")
    return units


def operation_for_step(step):
    """复用旧派发映射；普通业务写入须显式声明操作和真实后端副作用。"""
    legacy = (
        "upload"
        if step.get("op") == "upload"
        else {"ppt.submit-generation": "ppt", "feedback.submit-once": "feedback"}.get(
            step.get("action_ref")
        )
    )
    effects = step.get("effects")
    if (
        step.get("op") == "drag"
        and isinstance(effects, dict)
        and effects.get("real_backend_write") is True
        and "operation" not in effects
    ):
        raise Blocked("DRAG_OPERATION_DECLARATION_REQUIRED")
    if not isinstance(effects, dict) or "operation" not in effects:
        return legacy
    operation = effects["operation"]
    if (
        operation not in ("create", "update", "delete")
        or effects.get("real_backend_write") is not True
        or legacy is not None
        or step.get("op") not in ("click", "fill", "key", "drag")
        or (step.get("after") == "created" and operation != "create")
    ):
        raise Blocked("INVALID_OPERATION_DECLARATION")
    return operation


def operation_counts(plan):
    """旧版预算保持原口径，新增显式普通写入逐步计数，不猜测按钮文字。"""
    counts = {
        "ppt": ppt_count(plan),
        "feedback": feedback_count(plan),
        "upload": upload_count(plan),
        "create": 0,
        "update": 0,
        "delete": 0,
    }
    for step in plan["steps"]:
        operation = operation_for_step(step)
        if operation in ("create", "update", "delete"):
            counts[operation] += operation_units(step)
    return counts


def upload_budget_matches(plan, authorization):
    """有上传时必须明确给整数额度；无上传的旧计划兼容省略字段。"""
    limit = authorization.get("upload_limit", 0)
    return type(limit) is int and limit == upload_count(plan)


class OperationLedger:
    """持久化有副作用操作的授权与预留，结果未知时不回收次数。"""

    def __init__(self, path, grant):
        self.path, self.grant = Path(path), grant
        if (
            grant.get("confirmed") is not True
            or not isinstance(grant.get("id"), str)
            or not grant.get("project_id")
            or not isinstance(grant.get("limits"), dict)
            or any(type(v) is not int or v < 0 for v in grant["limits"].values())
        ):
            raise Blocked("OPERATION_GRANT_REQUIRED")
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def reserve(self, operation, key, plan_hash, identity, units=1):
        """在真实提交前持久化预留，重复进入同一动作沿用原记录。"""
        return self.reserve_many(
            [
                {
                    "operation": operation,
                    "key": key,
                    "plan_hash": plan_hash,
                    "identity": identity,
                    "units": units,
                }
            ]
        )

    def reserve_many(self, reservations):
        """一个按钮的多项副作用在同一锁内全部预留，任一失败不写入部分额度。"""
        if (
            not isinstance(reservations, list)
            or not reservations
            or any(
                row.get("operation") not in self.grant["limits"]
                or not row.get("identity")
                or type(row.get("units", 1)) is not int
                or not 1 <= row.get("units", 1) <= 1000
                for row in reservations
            )
        ):
            raise Blocked("OPERATION_SCOPE_OR_IDENTITY_MISSING")
        with self.path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = (
                json.loads(self.path.read_text())
                if self.path.exists()
                else {
                    "grant_id": self.grant["id"],
                    "project_id": self.grant["project_id"],
                    "limits": self.grant["limits"],
                    "reservations": {},
                }
            )
            if any(
                state[k] != self.grant[g]
                for k, g in (
                    ("grant_id", "id"),
                    ("project_id", "project_id"),
                    ("limits", "limits"),
                )
            ):
                raise Blocked("OPERATION_GRANT_CHANGED")
            changed = False
            for row in reservations:
                operation, key = row["operation"], row["key"]
                value = {
                    "operation": operation,
                    "plan_hash": row["plan_hash"],
                    "identity": row["identity"],
                    "status": "reserved_before_dispatch",
                }
                units = row.get("units", 1)
                if units != 1:
                    value["units"] = units
                prior = state["reservations"].get(key)
                if prior:
                    if prior != value:
                        raise Blocked("OPERATION_RESERVATION_CHANGED")
                    continue
                used = sum(
                    r.get("units", 1)
                    for r in state["reservations"].values()
                    if r["operation"] == operation
                )
                if used + units > self.grant["limits"][operation]:
                    raise Blocked("OPERATION_BUDGET_EXHAUSTED")
                state["reservations"][key] = value
                changed = True
            if changed:
                atomic_json(self.path, state)
            return state
