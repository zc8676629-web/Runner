"""统一父步骤与子流程事件的归属，避免子动作被误计为另一次方案创建。"""

from .engine import Blocked


def parent_event_step(plan, event, details):
    """将父层派发与核验事件映射回计划步骤，排除子流程事件。"""
    if event not in {"action_armed", "step_verified"} or details.get("subflow"):
        return None
    step = next((s for s in plan["steps"] if s["id"] == details.get("step")), None)
    if step is None:
        raise Blocked("UNKNOWN_PARENT_EVENT_ACTION: " + str(details.get("step")))
    return step


def is_creation_step(step):
    """按步骤后置条件识别真实创建，组合生成的步骤 ID 也必须计入创建账本。"""
    return bool(step and step.get("after") == "created")
