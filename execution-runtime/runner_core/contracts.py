"""定义通用执行器与产品适配之间的钩子约定。

通用核心依赖这些接口，不直接导入 业务产品 的业务规则。"""

from typing import Protocol


class ProductHooks(Protocol):
    """产品扩展接口：步骤前处理、自动推进和候选判断上下文。"""

    def before_step(self, engine, step) -> bool:
        """产品扩展点：在步骤开始前绑定业务基线或进行安全检查。"""
        ...

    def allow_auto_advance(self, step, snapshot) -> bool:
        """产品扩展点：核对系统自动推进是否已经满足当前步骤。"""
        ...

    def waits_for_product_generation(self, step, snapshot, record) -> bool:
        """明确区分产品仍在生成与执行器自身等待超时。"""
        ...

    def judgment_context(self, engine) -> dict:
        """产品扩展点：提供本步骤候选判断所需的业务上下文。"""
        ...


class NeutralHooks:
    """提供通用步骤钩子与本地缺陷草稿，产品按需覆盖。"""

    def before_step(self, engine, step):
        """默认不添加产品前置动作。"""
        return False

    def render_bug(self, finding, render_image):
        """用通用中文结构生成本地缺陷稿，产品可覆盖自己的格式。"""
        identity = finding.get("object") or finding.get("scheme") or {}
        lines = [
            f"# {finding['title']}",
            "",
            f"问题编号 {finding['id']}",
            f"测试对象 {identity.get('name') or identity.get('id', '')}",
            f"[打开测试对象]({identity['url']})",
            f"观察时间 {finding['observed_at']}",
            "",
            "## 复现步骤",
            "",
        ]
        for number, step in enumerate(finding["steps"], 1):
            lines.append(f"{number}. {step['text']}")
            for image in step.get("images", []):
                lines.extend(["", render_image(image), ""])
        lines.extend(
            [
                "",
                "## 实际结果",
                "",
                finding["actual"],
                "",
                "## 预期结果",
                "",
                finding["expected"],
                "",
                f"预期依据 {finding['expected_source']}",
                f"证据 {finding['evidence_source']}",
            ]
        )
        return "\n".join(lines) + "\n"

    def allow_auto_advance(self, step, snapshot):
        """默认不允许额外的产品自动推进。"""
        return False

    def waits_for_product_generation(self, step, snapshot, record):
        """产品未提供生成状态契约时沿用原执行等待上限。"""
        return False

    def judgment_context(self, engine):
        """默认不附加产品专属判断上下文。"""
        return {
            "object": engine.state.get("identity"),
            "bindings": engine.state.get("bindings", {}),
            "inputs": {
                key: {
                    **engine.plan["inputs"],
                    **engine.current_step.get("input_overrides", {}),
                }[key]
                for key in engine.plan.get("judgment_input_keys", [])
                if key in engine.plan.get("inputs", {})
            },
        }


def display_identity(state):
    """取得最新显示名称并保留稳定对象身份，供报告展示。"""
    identity = state.get("identity")
    if not identity:
        return None
    result = dict(identity)
    if state.get("object_display_name"):
        result["name"] = state["object_display_name"]
    return result
