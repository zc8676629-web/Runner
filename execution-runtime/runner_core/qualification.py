"""从已校验的冻结清单生成可移植的前端资格源码指纹，不生成就绪资格。

仅纳入产品观察器与公共执行代码的相对文件名和原始字节摘要；发布目录、
Action元数据及版本标签不进入payload。同代码新release可复用源码资格，最终gate另绑pin。
"""

import hashlib
import json
import re
from pathlib import PurePosixPath, PureWindowsPath

from .engine import Blocked


def canonical_payload_bytes(payload):
    """返回资格payload规范UTF-8字节：排序key、紧凑JSON、不转义中文、末尾一个LF。"""
    return (
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")


def qualification_payloads(manifest, product_id):
    """从verify_release返回的manifest生成observer/core payload及其原始字节SHA。

    返回qualification_sources={observer:sha,core:sha}及payloads={observer:dict,core:dict}。
    调用方使用canonical_payload_bytes逐个落盘即可供schema2 gate核对；本函数不生成
    runner_live_qualification，不接受spec声称的来源摘要，也不宣称任何动作已现场通过。
    """
    from .action_plans import NODE_EXECUTION_FILES
    from .projects import RUNTIME, load_project

    files = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(files, dict) or not files:
        raise Blocked("QUALIFICATION_MANIFEST_FILES_REQUIRED")
    for name, value in files.items():
        if (
            not isinstance(name, str)
            or not name
            or "\\" in name
            or PurePosixPath(name).is_absolute()
            or PureWindowsPath(name).drive
            or ".." in PurePosixPath(name).parts
            or not isinstance(value, str)
            or re.fullmatch(r"[0-9a-f]{64}", value) is None
        ):
            raise Blocked("QUALIFICATION_MANIFEST_INVALID")
    project = load_project(product_id)
    adapter_module = type(project.adapter).__module__
    module_name = adapter_module.replace(".", "/") + ".py"
    package_name = str(PurePosixPath(module_name).parent / "__init__.py")
    try:
        script_name = (
            project.adapter.script_path.resolve().relative_to(RUNTIME.resolve()).as_posix()
        )
    except (AttributeError, ValueError):
        raise Blocked("QUALIFICATION_OBSERVER_SCRIPT_NOT_REGISTERED") from None
    required = {module_name, script_name}
    if not required <= files.keys():
        raise Blocked("QUALIFICATION_OBSERVER_SOURCE_MISSING")
    observer_names = set(required)
    if package_name in files:
        observer_names.add(package_name)
    # 已注册观察器可能拼入同目录JS/MJS helper；不能只固定browser.js而漏掉实际执行代码。
    script_directory = PurePosixPath(script_name).parent
    observer_names.update(
        name
        for name in files
        if PurePosixPath(name).parent == script_directory
        and PurePosixPath(name).suffix in {".js", ".mjs"}
    )
    core_names = {
        name
        for name in files
        if PurePosixPath(name).suffix == ".py"
        and (name.startswith("runner_core/") or len(PurePosixPath(name).parts) == 1)
    }
    if not core_names:
        raise Blocked("QUALIFICATION_CORE_SOURCE_MISSING")
    # 只读冻结清单中的真实字节摘要，不以维护目录新源码替缺项补资格。
    # Node的原生操作、截图、上传、跨页及MCP传输都影响行为，必须随公共核心失效。
    if not set(NODE_EXECUTION_FILES) <= files.keys():
        raise Blocked("QUALIFICATION_NODE_CORE_SOURCE_MISSING")
    core_names.update(NODE_EXECUTION_FILES)
    payloads = {
        "observer": {
            "schema": 1,
            "kind": "runner_observer_sources",
            "files": {name: files[name] for name in sorted(observer_names)},
        },
        "core": {
            "schema": 1,
            "kind": "runner_core_sources",
            "files": {name: files[name] for name in sorted(core_names)},
        },
    }
    return {
        "qualification_sources": {
            key: hashlib.sha256(canonical_payload_bytes(payload)).hexdigest()
            for key, payload in payloads.items()
        },
        "payloads": payloads,
    }
