"""加载产品配置并实例化注册适配器。

统一约束工作区内路径和允许访问的站点，保持通用核心与产品业务隔离。"""

import importlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .engine import Blocked

RUNTIME = Path(__file__).resolve().parents[1]
ADAPTERS = {"example": "products.example.adapter"}


def finding_identity(finding):
    """兼容读取发现记录中的统一对象字段和旧方案字段。"""
    return finding.get("object") or finding.get("scheme") or {}


@dataclass(frozen=True)
class Project:
    """一个产品的只读配置、工作区和业务适配器。"""

    id: str
    config: dict
    workspace: Path
    adapter: object

    def path(self, key):
        """解析配置中的相对路径，并拒绝工作区外的绝对路径或上级跳转。"""
        relative = Path(self.config[key])
        result = (self.workspace / relative).resolve()
        if relative.is_absolute() or not result.is_relative_to(self.workspace):
            raise Blocked("PROJECT_PATH_OUTSIDE_WORKSPACE")
        return result

    def accepts_url(self, url):
        """判断 URL 是否属于该产品显式允许的源，拒绝带账号信息的地址。"""
        parsed = urlsplit(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        return not parsed.username and origin in self.config["allowed_origins"]

    def requires_environment_authorization(self, environment):
        """读取产品登记的、需要逐轮确认的执行站点。"""
        parsed = urlsplit(environment)
        return f"{parsed.scheme}://{parsed.netloc}" in self.config.get("authorization_environment_origins", [])

    def validate_authorization_environment(self, plan, authorization):
        """要求敏感站点的执行许可明确对应当次计划环境。"""
        environment = plan["environment"]
        if self.requires_environment_authorization(environment) and authorization.get("environment") != environment:
            raise Blocked("TASK_AUTHORIZATION_ENVIRONMENT_MISMATCH")


def load_project(project_id="example"):
    """加载注册产品及其适配器，检查配置路径均位于项目工作区。"""
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", project_id):
        raise Blocked("INVALID_PROJECT_ID")
    try:
        path = RUNTIME / "projects" / project_id / "project.json"
        config = json.loads(path.read_text())
    except (OSError, ValueError):
        raise Blocked("PROJECT_NOT_REGISTERED: " + project_id) from None
    if config.get("id") != project_id or config.get("adapter") not in ADAPTERS:
        raise Blocked("PROJECT_ADAPTER_NOT_REGISTERED")
    workspace = (path.parent / config["workspace"]).resolve()
    # 冻结包显式配置优先，维护源码从本机私有目录加载，不回写共享 project.json。
    if not config.get("jev_runtime", {}).get("python"):
        from .local_config import runtime_settings

        settings = runtime_settings(workspace, config.get("jev_runtime"))
        if settings:
            config["jev_runtime"] = settings
    module = importlib.import_module(ADAPTERS[config["adapter"]])
    project = Project(project_id, config, workspace, module.Adapter())
    for key in (
        "readiness_file",
        "bug_directory",
        "bug_template",
        "runtime_directory",
        "actions_directory",
    ):
        project.path(key)
    return project
