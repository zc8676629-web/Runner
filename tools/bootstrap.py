"""检查或安装分享版的锁定依赖；默认只检查，--apply 才产生本机安装。

不启动 Chrome、不下载浏览器、不建立 CDP 连接、不读取模型 Key。兼容环境只能
通过明确的复用参数使用，安装命令固定来自本项目的 uv.lock 和 package-lock.json。
"""

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

from doctor import ROOT, node_capabilities, python_capabilities


def inspect_bootstrap(
    *,
    root=ROOT,
    reuse_python=None,
    reuse_playwright_module=None,
    runner=subprocess.run,
    which=shutil.which,
    system=None,
):
    """检查前置工具并给出固定安装步骤；本函数不会执行安装命令。"""
    root = Path(root).resolve()
    checks = []

    def add(name, ok, code, next_command):
        row = {"name": name, "passed": bool(ok), "code": "READY" if ok else code}
        if not ok:
            row["next_command"] = next_command
        checks.append(row)

    current_system = platform.system() if system is None else system
    add(
        "操作系统", current_system in {"Darwin", "Linux"}, "POSIX_REQUIRED", ["使用 macOS 或 Linux"]
    )
    uv = which("uv")
    npm = which("npm")
    node = which("node")
    add("uv", bool(uv), "UV_MISSING", ["安装 uv 后重新运行 bootstrap --check"])
    add("npm", bool(npm), "NPM_MISSING", ["安装 Node.js 20+ 自带的 npm"])
    node_state = (
        node_capabilities(root, module_path=reuse_playwright_module, node=node, runner=runner)
        if node
        else {}
    )
    version = node_state.get("node_version", "")
    try:
        major = int(version.split(".")[0])
    except (ValueError, AttributeError):
        major = 0
    add("Node.js 20+", major >= 20, "NODE_VERSION_UNSUPPORTED", ["安装 Node.js 20+ 后重新检查"])
    interpreter = reuse_python or str(root / "vendor/jev-ultrafast/.venv/bin/python")
    if not Path(interpreter).is_file():
        interpreter = reuse_python or sys.executable
    python = python_capabilities(interpreter, runner=runner)
    if not reuse_python and python.get("version", []) < [3, 12] and uv:
        # 只离线查询 uv 已有的解释器，不在检查阶段下载或安装 Python。
        try:
            found = runner(
                [uv, "python", "find", "--offline", "3.12"],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            candidate = found.stdout.strip() if found.returncode == 0 else ""
            if candidate and Path(candidate).is_absolute():
                detected = python_capabilities(candidate, runner=runner)
                if detected.get("ok") and detected.get("version", []) >= [3, 12]:
                    interpreter, python = candidate, detected
        except (OSError, subprocess.SubprocessError):
            pass
    add(
        "Python 3.12+",
        python.get("ok") and python.get("version", []) >= [3, 12],
        "PYTHON_VERSION_UNSUPPORTED",
        ["uv", "python", "install", "3.12"],
    )
    if reuse_python:
        add(
            "复用 Python 依赖",
            all(
                python.get("dependencies", {}).get(n) for n in ("httpx", "browser_harness", "fcntl")
            ),
            "REUSED_PYTHON_DEPENDENCIES_MISSING",
            ["选择已具备 Jev 依赖的 Python 3.12+ 解释器"],
        )
    if reuse_playwright_module:
        module = Path(reuse_playwright_module).expanduser()
        add(
            "复用 Playwright",
            module.is_absolute()
            and module.is_file()
            and node_state.get("playwright_imported")
            and node_state.get("no_defaults"),
            "REUSED_PLAYWRIGHT_UNSUPPORTED",
            ["选择支持 noDefaults 的 Playwright 入口绝对路径"],
        )
    for name in ("vendor/jev-ultrafast/uv.lock", "package-lock.json", "package.json"):
        add(name, (root / name).is_file(), "LOCKFILE_MISSING", ["恢复完整源码包及锁文件"])
    commands = []
    if not reuse_python:
        commands.append(
            [
                uv or "uv",
                "sync",
                "--project",
                str(root / "vendor/jev-ultrafast"),
                "--frozen",
                "--group",
                "dev",
            ]
        )
    local_node_ready = all(
        node_state.get("dependencies", {}).get(n) for n in ("@babel/parser", "prettier")
    )
    if not (reuse_playwright_module and local_node_ready):
        commands.append([npm or "npm", "ci", "--ignore-scripts"])
    ready = all(item["passed"] for item in checks)
    return {
        "status": "READY_TO_APPLY" if ready else "NEEDS_PREREQUISITES",
        "mode": "check",
        "checks": checks,
        "commands": commands,
        "reuse": {"python": bool(reuse_python), "playwright": bool(reuse_playwright_module)},
        "selected_python": interpreter,
        "selected_playwright_module": str(Path(reuse_playwright_module).expanduser())
        if reuse_playwright_module
        else str(root / "node_modules/playwright-core/index.mjs"),
        "next_command": next(
            (c["next_command"] for c in checks if not c["passed"]),
            [sys.executable, "tools/bootstrap.py", "--apply"],
        ),
        "browser_downloads": 0,
        "browser_connections": 0,
        "model_calls": 0,
    }


def apply_bootstrap(report, *, root=ROOT, runner=subprocess.run):
    """仅执行通过预检的固定 argv；不使用 shell，失败不输出安装器原始日志。"""
    outcome = {**report, "mode": "apply", "executed_commands": 0}
    if report["status"] != "READY_TO_APPLY":
        return outcome
    environment = dict(os.environ)
    environment["PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD"] = "1"
    for command in report["commands"]:
        try:
            outcome["executed_commands"] += 1
            result = runner(
                command,
                cwd=Path(root),
                env=environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=600,
            )
            if result.returncode:
                outcome.update(
                    status="INSTALL_FAILED",
                    error_type="INSTALL_COMMAND_FAILED",
                    next_command=command,
                )
                return outcome
        except (OSError, subprocess.SubprocessError):
            outcome.update(
                status="INSTALL_FAILED",
                error_type="INSTALL_COMMAND_UNAVAILABLE",
                next_command=command,
            )
            return outcome
    outcome.update(
        status="DEPENDENCIES_INSTALLED", next_command=[sys.executable, "runner.py", "doctor"]
    )
    return outcome


def main(argv=None):
    """--check 与 --apply 互斥；已有环境必须通过显式参数选择。"""
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--apply", action="store_true")
    parser.add_argument("--reuse-python", help="已有兼容 Python 3.12+ 的绝对路径")
    parser.add_argument("--reuse-playwright-module", help="已有兼容 Playwright 入口文件的绝对路径")
    args = parser.parse_args(argv)
    report = inspect_bootstrap(
        reuse_python=args.reuse_python, reuse_playwright_module=args.reuse_playwright_module
    )
    if args.apply:
        report = apply_bootstrap(report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["status"] in {"READY_TO_APPLY", "DEPENDENCIES_INSTALLED"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
