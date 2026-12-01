"""校验本轮计划的禁止副作用边界，在浏览器连接与业务派发前拒绝风险叶子。

输入是可选计划约束和组合展开后的步骤；输出为归一化策略或明确拒绝异常。
本模块不保存授权账本，不推断页面名称/操作类型，也不提供覆盖禁令的选项。
"""

import copy

EXECUTION_EFFECTS = frozenset({"real_messaging", "financial", "billable"})
RISK_STATES = frozenset({"none", "present", "unresolved"})


class ExecutionPolicyError(ValueError):
    """表示策略无效或步骤触及禁止/未决副作用；此时业务动作尚未派发。"""

    def __init__(self, reason, *, step_id=None, action_id=None, effect=None, status=None):
        self.reason = reason
        self.step_id = step_id
        self.action_id = action_id
        self.effect = effect
        self.status = status
        self.dispatched = False
        fields = [reason, step_id, action_id, effect, status]
        super().__init__("EXECUTION_POLICY_REJECTED: " + ":".join(str(x) for x in fields if x))


def normalize_execution_policy(raw):
    """返回无授权信息的v1禁止策略副本；未设置返回None，非法字段直接拒绝。

    forbidden_effects必须显式列出非空、无重复的已知风险类别。策略只能限制，
    不接受override、例外名单或把未知状态解释为许可的配置。
    """
    if raw is None:
        return None
    if (
        not isinstance(raw, dict)
        or set(raw) != {"version", "forbidden_effects"}
        or type(raw.get("version")) is not int
        or raw["version"] != 1
    ):
        raise ExecutionPolicyError("invalid_policy_schema")
    forbidden = raw["forbidden_effects"]
    if (
        not isinstance(forbidden, list)
        or not forbidden
        or any(not isinstance(value, str) or value not in EXECUTION_EFFECTS for value in forbidden)
        or len(forbidden) != len(set(forbidden))
    ):
        raise ExecutionPolicyError("invalid_forbidden_effects")
    return {"version": 1, "forbidden_effects": copy.deepcopy(forbidden)}


def validate_execution_policy(plan):
    """校验展开后每个叶子的effects.execution_risks，不修改计划或接触浏览器。

    缺省策略保留旧计划行为。显式策略下，禁止项只有结构声明none才允许；
    present、unresolved、缺失和格式错误均抛ExecutionPolicyError。组合外壳的
    安全声明不能代替叶子声明，调用方必须在组合展开并保留叶子effects后调用。
    """
    policy = normalize_execution_policy(plan.get("execution_policy"))
    if policy is None:
        return
    steps = plan.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ExecutionPolicyError("expanded_leaf_steps_required")
    for step in steps:
        if not isinstance(step, dict):
            raise ExecutionPolicyError("invalid_leaf_step")
        context = {"step_id": step.get("id"), "action_id": step.get("action_ref")}
        # 不递归猜测组合DSL，拒绝未展开结构，避免外壳的none遮住真实提交叶子。
        if any(key in step for key in ("members", "steps")) or step.get("kind") == "composite":
            raise ExecutionPolicyError("unexpanded_composite", **context)
        effects = step.get("effects")
        risks = effects.get("execution_risks") if isinstance(effects, dict) else None
        if risks is not None and not isinstance(risks, dict):
            raise ExecutionPolicyError("invalid_risk_declaration", **context)
        if isinstance(risks, dict) and (
            set(risks) - EXECUTION_EFFECTS
            or any(
                not isinstance(value, str) or value not in RISK_STATES for value in risks.values()
            )
        ):
            raise ExecutionPolicyError("invalid_risk_declaration", **context)
        for effect in policy["forbidden_effects"]:
            status = risks.get(effect, "unresolved") if isinstance(risks, dict) else "unresolved"
            if status != "none":
                raise ExecutionPolicyError(
                    "forbidden_effect" if status == "present" else "unresolved_effect",
                    effect=effect,
                    status=status,
                    **context,
                )
