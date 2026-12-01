"""分层检查部署依赖与本机配置；不连接 Chrome、不读取 Key 内容、不请求模型。

本机检查和待现场验证分别输出。依赖存在只表示可以继续配置，正式网页、账户及
生成效果仍要在已有授权范围内验证。所有子进程使用参数数组，不拼接 shell 命令。
"""

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "execution-runtime"))
from runner_core.local_config import runtime_settings  # noqa: E402

PINNED_PLAYWRIGHT = "1.64.0-alpha-1790635538000"


def run_json(command, *, runner=subprocess.run, cwd=None, timeout=10):
    """读取本机工具的结构化结果；失败只保留稳定代码，不回显 stderr 或环境。"""
    try:
        result = runner(
            [str(part) for part in command],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if result.returncode:
            return {"ok": False, "code": "LOCAL_COMMAND_FAILED"}
        value = json.loads(result.stdout)
        if not isinstance(value, dict):
            raise ValueError("invalid envelope")
        return value
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"ok": False, "code": "LOCAL_COMMAND_UNAVAILABLE"}


def python_capabilities(executable, *, runner=subprocess.run):
    """实际运行指定解释器检查版本和包可见性，不读取模型凭据。"""
    if not isinstance(executable, (str, Path)) or not str(executable):
        return {"ok": False, "code": "PYTHON_NOT_EXECUTABLE"}
    path = Path(executable).expanduser()
    if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
        return {"ok": False, "code": "PYTHON_NOT_EXECUTABLE"}
    probe = (
        "import importlib.util,json,sys; "
        "print(json.dumps({'ok':True,'version':list(sys.version_info[:3]),"
        "'dependencies':{n:importlib.util.find_spec(n) is not None "
        "for n in ('httpx','browser_harness','fcntl')}}))"
    )
    result = run_json([path, "-c", probe], runner=runner)
    version = result.get("version")
    if (
        not isinstance(version, list)
        or len(version) != 3
        or any(type(v) is not int for v in version)
    ):
        return {"ok": False, "code": "PYTHON_PROBE_INVALID"}
    return result


def model_capabilities(executable, project, *, runner=subprocess.run):
    """真实导入当前分享源码及依赖，拒绝只有包目录而安装内容已损坏的环境。"""
    probe = r"""
import importlib, importlib.metadata, json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
answer = {"ok": False, "code": "JEV_MODEL_IMPORT_FAILED", "versions": {}}
try:
    for name in ("browser-harness", "httpx"):
        metadata = importlib.metadata.metadata(name)
        version = metadata.get("Version")
        if not version or not metadata.get("Name"):
            raise ValueError("dependency metadata unavailable")
        answer["versions"][name] = version
    module = importlib.import_module("jev_ultrafast.model")
    expected = Path(sys.argv[1]).resolve() / "jev_ultrafast/model.py"
    if Path(module.__file__).resolve() != expected:
        raise ValueError("unexpected model source")
    answer.update(ok=True, code="JEV_MODEL_IMPORT_READY")
except Exception as error:
    answer["error_type"] = type(error).__name__
print(json.dumps(answer))
"""
    return run_json([executable, "-c", probe, project], runner=runner)


def node_capabilities(root, *, module_path=None, node=None, runner=subprocess.run):
    """实际导入 Playwright，再静态核对 noDefaults 类型与实现；不调用 connectOverCDP。"""
    node = node or shutil.which("node")
    if not node:
        return {"ok": False, "code": "NODE_MISSING"}
    probe = r"""
const fs = require('node:fs');
const path = require('node:path');
const { createRequire } = require('node:module');
const { pathToFileURL } = require('node:url');
(async () => {
  const root = process.argv[1];
  const requested = process.argv[2];
  const localRequire = createRequire(path.join(root, 'package.json'));
  const dependencies = {};
  for (const name of ['@babel/parser', 'prettier']) {
    try { localRequire.resolve(name); dependencies[name] = true; }
    catch { dependencies[name] = false; }
  }
  let answer = { ok: true, node_version: process.versions.node, dependencies,
                 playwright_imported: false, no_defaults: false };
  try {
    const moduleFile = requested || localRequire.resolve('playwright-core');
    const imported = await import(pathToFileURL(moduleFile).href);
    const chromium = imported.chromium || imported.default?.chromium;
    answer.playwright_imported = typeof chromium?.connectOverCDP === 'function';
    const requireFromModule = createRequire(moduleFile);
    const packageFile = requireFromModule.resolve('playwright-core/package.json');
    const directory = path.dirname(packageFile);
    const metadata = JSON.parse(fs.readFileSync(packageFile, 'utf8'));
    const types = fs.readFileSync(path.join(directory, 'types/types.d.ts'), 'utf8');
    const implementation = fs.readFileSync(path.join(directory, 'lib/coreBundle.js'), 'utf8');
    answer.playwright_version = metadata.version;
    answer.no_defaults = /noDefaults\??\s*:\s*boolean/.test(types)
      && implementation.includes('noDefaults');
  } catch { answer.playwright_code = 'PLAYWRIGHT_NOT_READY'; }
  console.log(JSON.stringify(answer));
})().catch(() => console.log(JSON.stringify({ ok: false, code: 'NODE_PROBE_FAILED' })));
"""
    return run_json(
        [node, "-e", probe, root, str(Path(module_path).expanduser()) if module_path else ""],
        runner=runner,
        cwd=root,
    )


def private_key_file(path):
    """仅使用文件元数据核对普通文件、所有者、非空和权限；绝不读取内容。"""
    if not path or not isinstance(path, (str, Path)):
        return {"ok": False, "code": "KEY_PATH_MISSING"}
    file = Path(path).expanduser()
    try:
        metadata = file.lstat()
    except OSError:
        return {"ok": False, "code": "KEY_FILE_MISSING"}
    if not file.is_absolute() or not stat.S_ISREG(metadata.st_mode):
        return {"ok": False, "code": "KEY_NOT_REGULAR_FILE"}
    if metadata.st_uid != os.getuid():
        return {"ok": False, "code": "KEY_OWNER_MISMATCH"}
    if metadata.st_mode & 0o077:
        return {"ok": False, "code": "KEY_PERMISSIONS_TOO_OPEN"}
    if metadata.st_size == 0 or not metadata.st_mode & stat.S_IRUSR or not os.access(file, os.R_OK):
        return {"ok": False, "code": "KEY_FILE_NOT_READABLE"}
    return {"ok": True, "code": "PRIVATE_KEY_FILE_METADATA_READY"}


def inspect_environment(
    configured=False, *, root=ROOT, python=None, playwright_module=None, runner=subprocess.run
):
    """输出本机依赖和配置结论，现场连接及模型效果单独列为待验证。"""
    root = Path(root)
    checks = []

    def add(name, passed, code, advice, next_command=None):
        row = {"name": name, "passed": bool(passed), "code": code, "advice": advice}
        if next_command:
            row["next_command"] = next_command
        checks.append(row)

    settings = {}
    if configured:
        try:
            config = json.loads((root / "execution-runtime/projects/example/project.json").read_text())
            settings = runtime_settings(root, config.get("jev_runtime"))
            if not isinstance(settings, dict):
                raise ValueError("runtime configuration must be an object")
        except (OSError, ValueError, AttributeError):
            add("项目配置", False, "CONFIG_UNAVAILABLE", "先完成本机路径配置")
    interpreter = python or settings.get("python") or sys.executable
    py = python_capabilities(interpreter, runner=runner)
    version = py.get("version", [])
    add(
        "Python 3.12+",
        py.get("ok") and version >= [3, 12],
        "PYTHON_VERSION",
        "使用 Python 3.12+ 的环境",
    )
    for name in ("fcntl", "httpx", "browser_harness"):
        add(
            name,
            py.get("dependencies", {}).get(name),
            "PYTHON_DEPENDENCY",
            "先执行 bootstrap --apply",
        )
    package = root / "vendor/jev-ultrafast/jev_ultrafast"
    add("Jev 源码", (package / "model.py").is_file(), "JEV_SOURCE", "检查分享目录完整性")
    model = model_capabilities(interpreter, package.parent, runner=runner)
    add(
        "Jev模型真实导入",
        model.get("ok"),
        "JEV_MODEL_IMPORT_READY" if model.get("ok") else "JEV_MODEL_IMPORT_FAILED",
        "按锁文件修复本项目依赖后重查；包目录存在不代表安装完整",
        [
            "uv",
            "sync",
            "--project",
            "vendor/jev-ultrafast",
            "--frozen",
            "--group",
            "dev",
            "--reinstall",
        ],
    )
    node = node_capabilities(root, module_path=playwright_module, runner=runner)
    match = re.match(r"^(\d+)\.", str(node.get("node_version", "")))
    add(
        "Node.js 20+",
        bool(match and int(match[1]) >= 20),
        "NODE_VERSION",
        "安装 Node.js 20+ 并重新检查",
    )
    add(
        "Node 测试依赖",
        all(node.get("dependencies", {}).get(n) for n in ("@babel/parser", "prettier")),
        "NODE_DEPENDENCIES",
        "执行 npm ci --ignore-scripts",
    )
    add(
        "Playwright 实际导入",
        node.get("playwright_imported"),
        "PLAYWRIGHT_IMPORT",
        "按锁文件安装本项目依赖",
    )
    add(
        "Playwright noDefaults",
        node.get("no_defaults"),
        "PLAYWRIGHT_NO_DEFAULTS",
        "保留浏览器正常下载所需能力，使用锁定版本",
    )
    if configured:
        raw_python = settings.get("python")
        add(
            "配置解释器",
            isinstance(raw_python, str)
            and bool(raw_python)
            and python_capabilities(raw_python, runner=runner).get("ok"),
            "CONFIGURED_PYTHON",
            "配置可执行 Python 的绝对路径",
        )
        raw_project = settings.get("jev_project")
        path = (
            Path(raw_project).expanduser() if isinstance(raw_project, str) and raw_project else None
        )
        add(
            "配置 Jev 源码",
            path is not None
            and path.is_absolute()
            and path.is_dir()
            and (path / "jev_ultrafast/model.py").is_file(),
            "CONFIGURED_JEV_SOURCE",
            "配置包含 jev_ultrafast 的源码目录",
        )
        key_path = settings.get("key_file")
        key = (
            private_key_file(key_path) if key_path
            else {"ok": True, "code": "JEV_CREDENTIAL_OPTIONAL_FOR_FIXED_ACTIONS"}
        )
        add(
            "凭据文件元数据",
            key["ok"],
            key["code"],
            "使用模型判断时配置本人凭据文件，权限设为 600",
        )
        local_key = root / "local/secrets/jev.key"
        if local_key.exists():
            # 本机后补Key不能只保存在secrets里；冻结包也须显式升级到同一路径。
            configured_key = settings.get("key_file")
            current_key = (
                Path(configured_key).expanduser().absolute()
                if isinstance(configured_key, str) and configured_key
                else None
            )
            add(
                "Jev凭据与运行版本一致",
                current_key == local_key.absolute(),
                "RUNTIME_REFRESH_REQUIRED",
                "先核对并停止本人活动任务，再configure生成新冻结版本；不热改旧版本",
                ["python3", "runner.py", "configure"],
            )
    passed = all(c["passed"] for c in checks)
    return {
        "status": "PASS" if passed else "NEEDS_LOCAL_SETUP",
        "validation_level": "LAYERED",
        "checks": checks,
        "versions": {
            "python": version,
            "node": node.get("node_version"),
            "playwright": node.get("playwright_version"),
            "pinned_playwright": PINNED_PLAYWRIGHT,
            "model_dependencies": model.get("versions", {}),
        },
        "layers": {
            "local": "READY" if passed else "NEEDS_SETUP",
            "onsite": "PENDING: Chrome授权、页面绑定与正式效果需现场核验",
        },
        "browser_connections": 0,
        "model_calls": 0,
        "credential_content_read": False,
        "auxiliary_model": "OPTIONAL_NOT_CALLED",
    }


def main(argv=None):
    """按显式参数检查本机环境，输出可安全分享的分层诊断。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--configured", action="store_true")
    parser.add_argument("--python", help="明确复用的解释器绝对路径")
    parser.add_argument("--playwright-module", help="明确复用的 Playwright 入口文件绝对路径")
    args = parser.parse_args(argv)
    report = inspect_environment(
        args.configured, python=args.python, playwright_module=args.playwright_module
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["status"] == "PASS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
