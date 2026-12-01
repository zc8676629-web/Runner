"""一次运行完整离线回归，以模拟页面和提供方核查核心、分享工具及浏览器脚本。

旧测试的格式和历史文件依赖已修复，不再排除任何 Node 测试文件。
浏览器集成测试只启动自己的隔离 headless Chrome，不连接用户日常 Chrome，
不调用付费模型，也不执行产品业务站点。
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    """隔离原机凭据环境，跑完整离线套件；任何失败都返回非零状态。"""
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["RUNNER_TEST_PYTHON"] = sys.executable
    workbench_site = ROOT / "local/workbench-python" / (
        f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
    )
    env["PYTHONPATH"] = os.pathsep.join(
        [
            str(ROOT / "execution-runtime"),
            str(ROOT / "vendor/jev-ultrafast"),
            str(workbench_site),
        ]
    )
    for name in (
        "TYPESAFE_KEY_FILE",
        "TYPESAFE_API_KEY",
        "TEXT_MODEL_API_KEY",
        "RUNNER_AUX_CONFIG",
        "RUNNER_GITEE_CONFIG",
    ):
        env.pop(name, None)
    report = {
        "scope": "offline fixtures and isolated headless Chrome; no user Chrome connection or paid model calls",
        "excluded_node_test_files": [],
    }
    python = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-q",
            "execution-runtime/tests",
            "tests",
        ],
        cwd=ROOT,
        env=env,
    )
    report["python_exit_code"] = python.returncode
    node = shutil.which("node")
    if node:
        files = sorted(
            str(p.relative_to(ROOT))
            for directory in (ROOT / "execution-runtime/tests", ROOT / "tests")
            for p in directory.glob("*.test.mjs")
        )
        result = subprocess.run([node, "--test", *files], cwd=ROOT, env=env)
        report["node_exit_code"] = result.returncode
        report["node_test_files"] = len(files)
    else:
        report["node_exit_code"] = None
        report["node_missing"] = True
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["python_exit_code"] == report["node_exit_code"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
