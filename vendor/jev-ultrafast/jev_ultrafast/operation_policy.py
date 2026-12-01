"""用工作流声明的副作用类别核对本轮授权。"""

import re


class OperationPolicyError(ValueError):
    """工作流请求了一种明确禁止的副作用。"""


def forbidden_operations(authorization):
    """读取授权中明确禁止的副作用类别。"""
    if authorization is not None and not isinstance(authorization, dict):
        raise OperationPolicyError("Authorization must be an object")
    value = (authorization or {}).get("forbidden_operations", [])
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", item)
        for item in value
    ):
        raise OperationPolicyError("Invalid forbidden_operations categories")
    return frozenset(value)


def validate_operation_policy(plan, authorization):
    """拒绝计划及其检查点使用任何被禁止的额度类别。"""
    forbidden = forbidden_operations(authorization)
    if any(plan.get("budget", {}).get(kind, 0) for kind in forbidden):
        raise OperationPolicyError("Plan uses a forbidden operation")
    for route in plan["routes"]:
        for checkpoint in route["checkpoints"]:
            if any(checkpoint.get("uses", {}).get(kind, 0) for kind in forbidden):
                raise OperationPolicyError("Checkpoint uses a forbidden operation")
    return forbidden


def operation_guard(browser, forbidden):
    """限制不具备逐步副作用契约的旧工作流，只允许只读检查。"""
    if not forbidden:
        return None

    def guard(*, step, action):
        if step["op"] not in {"wait", "assert", "observe"}:
            raise OperationPolicyError(
                "Workflow cannot verify each step against forbidden operations; no input was sent"
            )

    return guard
