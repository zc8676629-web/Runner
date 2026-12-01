"""准备可离线验证的示例表单路线。"""

from .actions import build


def action_readiness(registry):
    """仅对实现明确的示例动作开放本地准备。"""
    return {key: "ready" for key, action in registry["actions"].items() if action["enabled"]}


def readiness_summary(group):
    """列出可准备的动作，正式产品的现场资格仍独立核验。"""
    actions = action_readiness(build("example-v1")) if group in {None, "form"} else {}
    return {"product_id": "example", "actions": actions}


def prepare_registry(spec, *, allow_uploads=False, allow_writes=False, allow_real_messaging=False):
    """透传已给定的本地示例输入，并使用计划版本冻结示例清单。"""
    if not isinstance(spec.get("action_version"), str) or not spec["action_version"]:
        raise ValueError("EXAMPLE_ACTION_VERSION_REQUIRED")
    return spec, build(spec["action_version"]), []
