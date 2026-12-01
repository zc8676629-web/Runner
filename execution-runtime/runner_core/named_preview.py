"""校验命名预览动作引用；URL权限只由worker启动时的可信产品策略提供。"""

import re


def validate_named_preview(step):
    """校验版本化策略引用；任务身份由Runner运行目录或队列租约另行注入。"""
    value = step.get("named_preview")
    if value is None:
        return
    if (
        step.get("op") != "click"
        or step.get("page_handoff") is not None
        or not isinstance(value, dict)
        or set(value) != {"version", "policy_id"}
        or type(value.get("version")) is not int
        or value["version"] != 1
        or not isinstance(value.get("policy_id"), str)
        or not re.fullmatch(r"[\w.-]{1,100}", value["policy_id"])
    ):
        raise ValueError("NAMED_PREVIEW_INVALID_DECLARATION")
