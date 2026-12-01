"""兼容旧导入路径的入口。实际能力维护在 runner_core 或 products/example，同一功能不要在此复制实现。"""

from runner_core.engine import Blocked as Blocked
from runner_core.engine import Engine as CoreEngine
from runner_core.engine import atomic_json as atomic_json
from runner_core.engine import digest as digest


class Engine(CoreEngine):
    def __init__(self, plan, adapter, judge, state_path, **kwargs):
        if "hooks" not in kwargs:
            from runner_core.projects import load_project

            kwargs["hooks"] = load_project(plan.get("project_id", "example")).adapter
        super().__init__(plan, adapter, judge, state_path, **kwargs)
