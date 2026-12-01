"""校验会改变窗口显示的原生动作；普通业务授权不自动允许进入全屏。"""

from .engine import Blocked


def changes_window_display(step):
    """当前仅支持声明过的原生全屏点击，不提供激活窗口或脚本全屏兜底。"""
    effects = step.get("effects") or {}
    if "window_display_change" not in effects:
        return False
    if (
        effects["window_display_change"] != "fullscreen"
        or step.get("op") != "click"
        or effects.get("real_backend_write") is not False
        or step.get("allow_preexisting") is not False
        or any(step.get(key) for key in ("page_handoff", "download", "upload"))
    ):
        raise Blocked("INVALID_WINDOW_DISPLAY_DECLARATION")
    return True


def require_window_permission(plan, permission):
    """只接受授权文件中的精确步骤名单；此许可不得由计划输入或旧授权推断。"""
    expected = [step["id"] for step in plan.get("steps", []) if changes_window_display(step)]
    if not expected:
        if permission is not None:
            raise Blocked("UNUSED_WINDOW_DISPLAY_PERMISSION")
        return None
    if (
        not isinstance(permission, dict)
        or set(permission) - {"confirmed", "step_ids", "source", "activate_pinned_target"}
        or permission.get("confirmed") is not True
        or permission.get("step_ids") != expected
        or not isinstance(permission.get("source"), str)
        or not permission["source"].strip()
        or (
            "activate_pinned_target" in permission
            and type(permission["activate_pinned_target"]) is not bool
        )
    ):
        raise Blocked("WINDOW_DISPLAY_PERMISSION_REQUIRED")
    return permission
