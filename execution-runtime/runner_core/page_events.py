"""为页面观察附加变化版本，并构造有限等待表达式。

DOM 变化用于唤醒重新观察，业务成功仍须单独核验。"""

import json
from pathlib import Path

from .javascript_expression import expression_source

SOURCE = expression_source(Path(__file__).with_suffix(".js").read_text(encoding="utf-8"))


def wrap_observation(expression, policy, mode):
    """将产品观察表达式与页面变化监听组合，返回当前修订版本。"""
    if policy.get("kind") != "page_events":
        return expression
    return (
        "(async()=>{const watch=("
        + SOURCE
        + ")("
        + json.dumps(policy)
        + ");const result=await("
        + expression
        + ");"
        + ("result.page_revision=watch.revision;" if mode == "observe" else "")
        + "return result;})()"
    )


def wait_expression(policy, url, revision, timeout_ms):
    """构造有限等待表达式，页面版本变化后尽快返回重读。"""
    return (
        "("
        + SOURCE
        + ")("
        + ",".join(json.dumps(v) for v in (policy, url, revision, timeout_ms))
        + ")"
    )
