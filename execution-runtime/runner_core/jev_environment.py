"""准备 Jev 导入路径、固定模型和凭据引用，并为子进程构造环境。

预检只检查本地配置，不发送模型请求，也不把凭据写入执行日志。"""

import importlib
import os
import sys
from pathlib import Path

PINNED_MODEL = "jev-1.13.0"


class JevEnvironmentError(RuntimeError):
    """本地模型依赖或凭据预检失败，仅保留安全错误类型。"""

    def __init__(self, code, error_type=None):
        self.code = code
        self.error_type = error_type
        super().__init__(code)


def prepare_model(jev_project=None, *, require_credential=True):
    """检查 Jev 包与既有凭据可用，返回模块和凭据；此函数不发送模型请求。"""
    if jev_project:
        project = Path(jev_project).expanduser().resolve()
        if not (project / "jev_ultrafast").is_dir():
            raise JevEnvironmentError("JEV_PROJECT_UNAVAILABLE")
        if str(project) not in sys.path:
            sys.path.insert(0, str(project))
    try:
        # Normal package import deliberately checks browser_harness and all real
        # package dependencies; never bypass __init__ by loading model.py alone.
        model = importlib.import_module("jev_ultrafast.model")
    except (ImportError, OSError, ValueError, RuntimeError) as error:
        raise JevEnvironmentError("JEV_DEPENDENCY_NOT_READY", type(error).__name__) from None
    key = None
    if require_credential:
        try:
            key = model.typesafe_key()
        except (OSError, ValueError, TypeError, RuntimeError) as error:
            raise JevEnvironmentError("JEV_CREDENTIAL_NOT_READY", type(error).__name__) from None
        if not isinstance(key, str) or not key.strip():
            raise JevEnvironmentError("JEV_CREDENTIAL_NOT_READY")
    return model, key


def preflight_plan(plan):
    """计划允许 Jev 兜底时先检查固定模型、导入和本地凭据，防止跑到一半才发现缺配置。"""
    if not any(step.get("allow_jev") for step in plan.get("steps", [])):
        return {"status": "NOT_REQUIRED", "model_call_count": 0}
    model_name = os.environ.setdefault("TYPESAFE_MODEL", PINNED_MODEL)
    if model_name != PINNED_MODEL:
        raise JevEnvironmentError("JEV_MODEL_NOT_PINNED")
    prepare_model(plan.get("jev_project"))
    return {
        "status": "READY",
        "model": PINNED_MODEL,
        "model_call_count": 0,
    }


def launch_settings(config, *, python=None, jev_project=None, key_file=None):
    """读取启动配置并核对可执行 Python、Jev 源码和凭据文件路径。"""
    settings = config.get("jev_runtime", {})
    values = {
        "python": python or settings.get("python"),
        "jev_project": jev_project or settings.get("jev_project"),
        "key_file": key_file or settings.get("key_file"),
        "model": settings.get("model", PINNED_MODEL),
    }
    if values["model"] != PINNED_MODEL:
        raise JevEnvironmentError("JEV_MODEL_NOT_PINNED")
    for field in ("python", "jev_project", "key_file"):
        if not isinstance(values[field], str) or not values[field].strip():
            raise JevEnvironmentError("JEV_LAUNCH_SETTING_MISSING")
        path = Path(values[field]).expanduser()
        if not path.is_absolute():
            raise JevEnvironmentError("JEV_LAUNCH_PATH_NOT_ABSOLUTE")
        # Do not resolve the Python symlink: that would discard its venv.
        values[field] = str(path)
    if not Path(values["python"]).is_file() or not os.access(values["python"], os.X_OK):
        raise JevEnvironmentError("JEV_PYTHON_NOT_EXECUTABLE")
    if not (Path(values["jev_project"]) / "jev_ultrafast").is_dir():
        raise JevEnvironmentError("JEV_PROJECT_UNAVAILABLE")
    return values


def launch_environment(settings, runtime_directory, inherited=None):
    """为子进程构造明确的模型与路径环境，不记录凭据原文。"""
    env = dict(os.environ if inherited is None else inherited)
    # The selected existing file is authoritative, rather than an accidental
    # different API key inherited from a shell. No values are logged.
    env.pop("TYPESAFE_API_KEY", None)
    env["TYPESAFE_KEY_FILE"] = settings["key_file"]
    env["TYPESAFE_MODEL"] = PINNED_MODEL
    env["PYTHONPATH"] = os.pathsep.join(
        [str(runtime_directory), settings["jev_project"]]
        + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])
    )
    return env
