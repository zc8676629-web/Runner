"""队列启动前检查环境并构造子进程启动参数。

保持当前配置与固定发布版本，不在运行时登录、安装依赖或重建浏览器连接。"""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from runner_core.jev_environment import (
    JevEnvironmentError,
    launch_environment,
    launch_settings,
)
from runner_core.projects import load_project

ROOT = Path(__file__).resolve().parent
PROBE = """
import json
from runner_core.jev_environment import prepare_model, JevEnvironmentError
try:
    prepare_model()
except JevEnvironmentError as error:
    print(json.dumps({'status': error.code, 'error_type': error.error_type,
                      'model_call_count': 0}))
    raise SystemExit(2)
print(json.dumps({'status': 'READY', 'model_call_count': 0}))
"""


def queue_requires_jev(root):
    """按待执行计划判断是否需要模型；固定动作不因未配置可选凭据而阻塞。"""
    path = Path(root) / "queue.json"
    if not path.is_file():
        return True  # 独立环境检查保留完整模型预检语义。
    from runner_core.release_compiler import compile_pinned_plan

    tasks = json.loads(path.read_text())["tasks"]
    for task in tasks.values():
        if task["status"] not in {"ready", "running", "blocked"}:
            continue
        plan = compile_pinned_plan(task["spec"], task["release"])
        if any(step.get("allow_jev") for step in plan["steps"]):
            return True
    return False


def main(argv=None):
    """读取启动参数，完成本地预检后运行指定产品队列。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    parser.add_argument("--project", default="example")
    parser.add_argument("--session-file", default="/tmp/runner_session.json")
    parser.add_argument("--python")
    parser.add_argument("--jev-project")
    parser.add_argument("--key-file")
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args(argv)
    try:
        project = load_project(args.project)
        needs_jev = queue_requires_jev(args.root)
        settings = (
            launch_settings(
                project.config,
                python=args.python,
                jev_project=args.jev_project,
                key_file=args.key_file,
            )
            if needs_jev
            else {"python": args.python or sys.executable}
        )
        review_settings = None
        if not needs_jev and not args.check_only:
            try:
                review_settings = launch_settings(
                    project.config,
                    python=args.python,
                    jev_project=args.jev_project,
                    key_file=args.key_file,
                )
            except JevEnvironmentError:
                # 固定步骤先正常执行。真正遇到页面停顿时才报告缺少复核配置。
                pass
            if review_settings:
                settings = review_settings
        env = (
            launch_environment(settings, ROOT) if needs_jev or review_settings else dict(os.environ)
        )
        if not needs_jev and not review_settings:
            for name in ("TYPESAFE_API_KEY", "TYPESAFE_KEY_FILE"):
                env.pop(name, None)
            env["PYTHONPATH"] = str(ROOT)
        probe = (
            subprocess.run(
                [settings["python"], "-c", PROBE],
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            if needs_jev
            else None
        )
        # Import-time stderr may contain paths or provider internals. Surface
        # only our allowlisted readiness codes; never echo subprocess stderr.
        try:
            result = json.loads(probe.stdout) if probe else {"status": "READY"}
        except (ValueError, TypeError):
            result = {"status": "JEV_PREFLIGHT_FAILED", "model_call_count": 0}
        allowed = {
            "READY",
            "JEV_PROJECT_UNAVAILABLE",
            "JEV_DEPENDENCY_NOT_READY",
            "JEV_CREDENTIAL_NOT_READY",
            "JEV_PREFLIGHT_FAILED",
        }
        if not isinstance(result, dict) or result.get("status") not in allowed:
            result = {"status": "JEV_PREFLIGHT_FAILED", "model_call_count": 0}
        if (probe and probe.returncode != 0) or result.get("status") != "READY":
            print(json.dumps({"status": result["status"], "model_call_count": 0}))
            return 2
    except (JevEnvironmentError, OSError, subprocess.SubprocessError) as error:
        code = error.code if isinstance(error, JevEnvironmentError) else "JEV_PREFLIGHT_FAILED"
        print(json.dumps({"status": code, "model_call_count": 0}))
        return 2
    if args.check_only:
        print(json.dumps({"status": "READY", "model_call_count": 0}))
        return 0
    # Queue children inherit both the chosen venv executable and these env vars.
    os.execve(
        settings["python"],
        [
            settings["python"],
            str(ROOT / "task_queue.py"),
            "--root",
            args.root,
            "--project",
            args.project,
            "--session-file",
            args.session_file,
        ],
        env,
    )


if __name__ == "__main__":
    sys.exit(main())
