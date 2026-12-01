"""为独立本地 HTML 表单接入 Runner 的观察和计划校验。"""

from pathlib import Path

from runner_core.contracts import NeutralHooks
from runner_core.engine import Blocked

ORIGIN = "http://127.0.0.1:8765"


class Adapter(NeutralHooks):
    """用示例页的 DOM 检查等待和填写，沿用公共执行和缺陷模板。"""

    script_path = Path(__file__).with_name("browser.js")

    def validate_inputs(self, inputs, steps):
        """填写步骤必须收到预先确定的文本。"""
        if any(step["op"] == "fill" for step in steps) and not isinstance(inputs.get("name"), str):
            raise Blocked("EXAMPLE_NAME_REQUIRED")

    def validate_plan(self, plan):
        """限定示例适配器只操作本地示例页。"""
        if plan["environment"] != ORIGIN + "/" or plan["start_url"] != ORIGIN + "/index.html":
            raise Blocked("EXAMPLE_LOCAL_PAGE_REQUIRED")
        self.validate_inputs(plan["inputs"], plan["steps"])
        if any(
            (step["op"], step["after"]) not in {("wait", "form_visible"), ("fill", "value_verified")}
            for step in plan["steps"]
        ):
            raise Blocked("EXAMPLE_ACTION_UNSUPPORTED")

    def handle_interrupt(self, session, interrupt, identity, bindings, run_dir, remaining_ms):
        """为示例页之外的中断保留现场，由执行者复核。"""
        raise Blocked("EXAMPLE_UNEXPECTED_INTERRUPT")
