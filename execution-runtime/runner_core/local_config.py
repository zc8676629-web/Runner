"""读取安装者自己的运行配置；共享产品定义不保存本机路径或凭据。

旧配置仅用于平滑迁移。新配置统一写入被 Git 忽略的 local/runtime.json，
冻结包可以保留已固定的运行配置，不随维护源码的本机配置变更。
"""

import copy
import json
from pathlib import Path


def runtime_settings(workspace, legacy=None):
    """读取私有模型路径配置，不读取 Key 内容，也不借用另一检出的依赖。"""
    path = Path(workspace) / "local/runtime.json"
    if path.exists():
        value = json.loads(path.read_text(encoding="utf-8"))
        if value.get("schema") != 1 or not isinstance(value.get("jev_runtime"), dict):
            raise ValueError("INVALID_LOCAL_RUNTIME_CONFIGURATION")
        return copy.deepcopy(value["jev_runtime"])
    return copy.deepcopy(legacy or {})


def current_runtime_path(workspace, product_id="example"):
    """产品运行指针始终位于私有目录，源码仓库只保存未配置模板。"""
    return Path(workspace) / "local/current-runtimes" / (product_id + ".json")
