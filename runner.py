"""Runner统一入口：首次安装、接手诊断、浏览器、计划与结果工具。

本文件只调度已有模块，业务动作仍由版本化 Action 和原执行内核运行。
系统 Python 可显示帮助/安装依赖；需要运行核心时自动选本项目解释器。
"""

import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOCAL_CONFIG = ROOT / "local/runner.local.json"


def settings(path=LOCAL_CONFIG):
    """仅读取本地路径配置，不读取Key或浏览器会话内容。"""
    return json.loads(Path(path).read_text()) if Path(path).is_file() else {}


def python_path():
    """优先本项目虚拟环境，兼容显式配置的已有环境，不解析掉venv符号链接。"""
    configured = settings().get("python")
    candidates = [configured, str(ROOT / "vendor/jev-ultrafast/.venv/bin/python")]
    return next(
        (p for p in candidates if p and Path(p).is_file() and os.access(p, os.X_OK)), sys.executable
    )


def invoke(script, arguments, *, executable=None):
    """固定脚本路径与参数数组，不通过shell、不修改调用方工作目录。"""
    environment = dict(os.environ)
    # 新副本没有配置时不能继承父Agent正在使用的另一项目模型账户。
    environment.pop("RUNNER_AUX_CONFIG", None)
    auxiliary = ROOT / "local/auxiliary.json"
    if auxiliary.is_file():
        environment["RUNNER_AUX_CONFIG"] = str(auxiliary)
    return subprocess.run(
        [executable or python_path(), str(ROOT / script), *arguments],
        cwd=ROOT,
        env=environment,
        check=False,
    ).returncode


def atomic_private(path, value):
    """原子发布本机配置，目录及文件分别仅本人可写读。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            os.chmod(temporary, 0o600)
            json.dump(value, handle, ensure_ascii=False, indent=2)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def configure(argv):
    """配置本机运行路径并调用已有冻结工具；不连接Chrome、不请求模型。"""
    selector = argparse.ArgumentParser(add_help=False)
    selector.add_argument("--product", default="example")
    selected, _ = selector.parse_known_args(argv)
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", selected.product):
        selector.error("产品ID格式不正确")
    config_path = (
        LOCAL_CONFIG
        if selected.product == "example"
        else ROOT / "local/products" / selected.product / "browser.json"
    )
    previous = settings() if selected.product == "example" else settings(config_path)
    project_file = ROOT / "execution-runtime/projects" / selected.product / "project.json"
    product_origin = "http://127.0.0.1:8765/"
    if project_file.is_file():
        origins = json.loads(project_file.read_text()).get("allowed_origins", [])
        if origins:
            product_origin = origins[0].rstrip("/") + "/"
    parser = argparse.ArgumentParser(description=configure.__doc__)
    parser.add_argument("--product", default=selected.product)
    parser.add_argument("--python")
    parser.add_argument("--key-file", type=Path)
    parser.add_argument("--playwright-module", type=Path)
    parser.add_argument(
        "--cdp", default=previous.get("cdp", "ws://127.0.0.1:9222/devtools/browser")
    )
    parser.add_argument(
        "--environment",
        default=previous.get("environment", product_origin),
    )
    parser.add_argument("--port", type=int, default=previous.get("port", 58627))
    parser.add_argument("--version")
    args = parser.parse_args(argv)
    from urllib.parse import urlsplit

    endpoint, environment = urlsplit(args.cdp), urlsplit(args.environment)
    if (
        endpoint.scheme not in {"ws", "wss", "http", "https"}
        or endpoint.hostname not in {"localhost", "127.0.0.1", "::1"}
        or endpoint.username
        or endpoint.query
        or endpoint.fragment
    ):
        parser.error("CDP需为明确的本机无认证地址")
    if (
        environment.scheme not in {"http", "https"}
        or not environment.hostname
        or environment.username
        or environment.password
        or environment.query
        or environment.fragment
    ):
        parser.error("产品环境需为无账号/查询参数的http(s)根地址")
    if not 1024 <= args.port <= 65535:
        parser.error("端口范围为1024至65535")
    runtime_python = args.python or python_path()
    module = (
        Path(
            args.playwright_module
            or previous.get("playwright_module")
            or ROOT / "node_modules/playwright-core/index.mjs"
        )
        .expanduser()
        .absolute()
    )
    if not module.is_file():
        parser.error("缺少Playwright依赖，先执行runner.py setup --apply")
    session = config_path.parent / "browser-session.json"
    if session.exists():
        # 不为配置方便迁移或重置已有浏览器；让使用者先核对自己拥有的服务。
        parser.error("已有浏览器会话记录，先用browser status核对；停止自己拥有的服务后再配置")
    forwarded = ["--python", runtime_python, "--product", args.product]
    if args.key_file:
        forwarded.extend(["--key-file", str(args.key_file.expanduser().absolute())])
    if args.version:
        forwarded.extend(["--version", args.version])
    code = invoke("tools/configure_local.py", forwarded, executable=runtime_python)
    if code:
        return code
    value = {
        "schema": 1,
        "python": str(Path(runtime_python).expanduser().absolute()),
        "playwright_module": str(module),
        "cdp": args.cdp,
        "environment": args.environment,
        "port": args.port,
        "session_file": str(session),
        "pin_file": str(config_path.parent / "execution-tab.json"),
        "output_root": str(config_path.parent / "evidence"),
    }
    atomic_private(config_path, value)
    print(
        json.dumps(
            {
                "status": "CONFIGURED",
                "config": str(config_path),
                "product_id": args.product,
                "next_command": [runtime_python, "runner.py", "doctor", "--configured"],
                "browser_connections": 0,
                "model_calls": 0,
                "previous_configuration": bool(previous),
            },
            ensure_ascii=False,
        )
    )
    return 0


def install_skills(argv):
    """显式安装两个自包含Skill，不覆盖已存在的接收方修改。"""
    parser = argparse.ArgumentParser(description=install_skills.__doc__)
    parser.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args(argv)
    destination = args.destination.expanduser().resolve()
    names = ["runner-set-up", "runner-run"]
    if any((destination / name).exists() for name in names):
        parser.error("目标Skill已存在；先比较修改，禁止自动覆盖")
    destination.mkdir(parents=True, exist_ok=True)
    for name in names:
        shutil.copytree(ROOT / "skills" / name, destination / name)
        # 同一宿主可能把Skill复制走；绝对项目定位只保存在接收方本机安装记录。
        atomic_private(destination / name / "project-location.json", {"runner_root": str(ROOT)})
    print(
        json.dumps(
            {
                "status": "SKILLS_INSTALLED",
                "destination": str(destination),
                "skills": names,
                "host_refresh_required": True,
            },
            ensure_ascii=False,
        )
    )
    return 0


def initialize(argv):
    """首次安装、终端隐藏输入本人凭据并生成本机配置，不启动浏览器或请求模型。"""
    parser = argparse.ArgumentParser(description=initialize.__doc__)
    parser.add_argument("--install", action="store_true", help="按锁文件安装依赖，不安装浏览器")
    parser.add_argument("--profile", type=Path, help="Agent准备的不含Key的服务/模型配置")
    parser.add_argument("--product", default="example", help="首次配置的已注册产品")
    args = parser.parse_args(argv)
    code = invoke(
        "tools/bootstrap.py", ["--apply" if args.install else "--check"], executable=sys.executable
    )
    if code or not args.install:
        return code
    forwarded = ["--profile", str(args.profile.resolve())] if args.profile else []
    code = invoke("tools/credentials.py", forwarded)
    if code:
        return code
    key_file = ROOT / "local/secrets/jev.key"
    config_args = ["--product", args.product] if args.product != "example" else []
    if key_file.is_file():
        config_args += ["--key-file", str(key_file)]
    local_config = (
        LOCAL_CONFIG
        if args.product == "example"
        else ROOT / "local/products" / args.product / "browser.json"
    )
    if not local_config.is_file():
        code = configure(config_args)
        if code:
            return code
    else:
        module_spec = importlib.util.spec_from_file_location(
            "runner_credentials_status", ROOT / "tools/credentials.py"
        )
        credentials = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(credentials)
        if credentials.credential_status(root=ROOT)["runtime_refresh_required"]:
            if (local_config.parent / "browser-session.json").exists():
                # 新Key不回写旧冻结包；已有连接和运行任务由接手者受控收尾。
                print(
                    json.dumps(
                        {
                            "status": "RUNTIME_REFRESH_REQUIRED",
                            "next_command": ["python3", "runner.py", "configure"],
                            "browser_reconnected": False,
                            "active_release_changed": False,
                        },
                        ensure_ascii=False,
                    )
                )
                return 2
            code = configure(config_args)
            if code:
                return code
    print(
        json.dumps(
            {
                "status": "INITIALIZED",
                "next_command": [python_path(), "runner.py", "doctor", "--configured"],
                "browser_started": False,
                "model_calls": 0,
            },
            ensure_ascii=False,
        )
    )
    return 0


def queue_command(argv):
    """把审核完成的spec和授权交给已有TaskQueue，执行入口继续使用冻结版本。"""
    parser = argparse.ArgumentParser(description=queue_command.__doc__)
    parser.add_argument("operation", choices=["enqueue", "seal", "run", "parallel", "reconcile-steps"])
    parser.add_argument("--queue", type=Path, required=True)
    parser.add_argument("--project", default="example")
    parser.add_argument("--task-id")
    parser.add_argument("--spec", type=Path)
    parser.add_argument("--authorization", type=Path)
    parser.add_argument("--release", type=Path)
    parser.add_argument("--dependency", action="append", default=[])
    parser.add_argument("--check-only", action="store_true")
    browser = parser.add_mutually_exclusive_group()
    browser.add_argument("--config", type=Path, help="本机浏览器配置；多产品不沿用其他产品的会话")
    browser.add_argument("--browser", choices=("webkit",), help="使用当前产品的独立 WebKit 会话")
    parser.add_argument(
        "--target-id", action="append", default=[], help="并行池现有标签ID，最多3个"
    )
    parser.add_argument("--environment", help="并行任务允许的完整环境前缀")
    parser.add_argument("--evidence", help="本批并行配置的指令或依据")
    parser.add_argument("--resolution", type=Path, help="核销已归还标签的旧步骤所需的本地证据清单")
    args = parser.parse_args(argv)
    if args.browser and args.operation != "run":
        parser.error("--browser 仅用于 queue run")
    if args.operation == "run":
        product_config = ROOT / "local/products" / args.project / "browser.json"
        if args.browser == "webkit":
            from tools.browser_service import ServiceError, webkit_config_path

            try:
                args.config = webkit_config_path(args.project, root=ROOT)
            except ServiceError as error:
                parser.error(str(error))
            if not args.config.is_file():
                parser.error("先执行 browser configure-webkit --product " + args.project)
        config = settings(
            args.config or (product_config if product_config.exists() else LOCAL_CONFIG)
        )
        if args.browser == "webkit" and (
            config.get("browser_engine") != "webkit" or not config.get("session_file")
        ):
            parser.error("WebKit 配置缺少浏览器类型或会话文件")
        forwarded = ["--root", str(args.queue.resolve()), "--project", args.project]
        if config.get("session_file"):
            forwarded.extend(["--session-file", config["session_file"]])
        if args.check_only:
            forwarded.append("--check-only")
        return invoke("execution-runtime/launch_queue.py", forwarded)
    sys.path.insert(0, str(ROOT / "execution-runtime"))
    from runner_core.task_queue import TaskQueue

    queue = TaskQueue(args.queue, project_id=args.project)
    if args.operation == "parallel":
        if not args.target_id or not args.environment or not args.evidence:
            parser.error("parallel需要target-id/environment/evidence，仅配置本地队列")
        queue.configure_parallel(
            target_ids=args.target_id, environment=args.environment, evidence=args.evidence
        )
    elif args.operation == "seal":
        queue.seal()
    elif args.operation == "reconcile-steps":
        if not args.task_id or not args.resolution:
            parser.error("reconcile-steps需要task-id和resolution")
        proof = json.loads(args.resolution.read_text())
        queue.reconcile_released_steps(
            args.task_id, recovered=proof.get("recovered", {}), obsolete=proof.get("obsolete", {}),
            evidence=proof["evidence"],
        )
    else:
        if not all([args.task_id, args.spec, args.authorization, args.release]):
            parser.error("enqueue需要task-id/spec/authorization/release，全部来自本批真实材料")
        queue.enqueue(
            args.task_id,
            json.loads(args.spec.read_text()),
            args.release,
            json.loads(args.authorization.read_text()),
            dependencies=args.dependency,
        )
    print(
        json.dumps(
            {
                "status": {
                    "enqueue": "ENQUEUED",
                    "seal": "SEALED",
                    "parallel": "PARALLEL_CONFIGURED",
                    "reconcile-steps": "STEPS_RECONCILED",
                }[args.operation],
                "queue": str(args.queue.resolve()),
                "task_id": args.task_id,
                "browser_connections": 0,
                "remote_writes": 0,
            },
            ensure_ascii=False,
        )
    )
    return 0


def repair_runtime(argv):
    """迁移已停止的独立运行到修复版本，沿用原授权并保留派发状态。"""
    sys.path.insert(0, str(ROOT / "execution-runtime"))
    from runner_core.runtime_repair import main as repair

    return repair(argv)


def main(argv=None):
    """分发用户明确选择的能力，默认帮助不安装、不联网、不启动浏览器。"""
    argv = list(sys.argv[1:] if argv is None else argv)
    commands = {
        "init": "首次入口；--install安装依赖并在终端隐藏输入本人Key",
        "credentials": "配置本人凭据和可选模型；--check只检查",
        "setup": "检查或安装锁定依赖（默认只检查）",
        "configure": "生成本机路径配置和冻结版本",
        "doctor": "分层检查环境与配置，零模型请求",
        "browser": "管理 Chrome 持久连接和独立 WebKit 后台会话",
        "actions": "按功能和ID读取所需Action",
        "models": "模型检查；--live才发一次真实请求",
        "files": "准备上传文件／视频元数据，不连接浏览器、不上传",
        "queue": "计划编译入队、封口和运行",
        "repair-runtime": "同路线源码修复迁移，保留断点、未知派发和原额度",
        "review": "独立三并发全稿审核队列、固定产物与候选结果",
        "status": "只读查看当前队列和阻塞",
        "watch": "程序等待有意义的变化，模型不空轮询",
        "dashboard": "在本机查看多队列、并发任务、进度和卡点",
        "workbench": "按项目管理测试、保存 Bug 草稿、提交和回查 Gitee",
        "bugs": "生成独立Bug并持续追加本批清单",
        "gitee": "按接收方接口配置读取或提交已审批原文",
        "skills": "显式安装Skill，不覆盖已有修改",
        "verify-browser": "独立临时headless浏览器验证共享能力",
    }
    if not argv or argv[0] in {"-h", "--help"}:
        print("Runner统一入口：python3 runner.py <命令> --help\n")
        for name, description in commands.items():
            print(f"  {name:16} {description}")
        return 0
    command, rest = argv[0], argv[1:]
    if command not in commands:
        print(json.dumps({"status": "UNKNOWN_COMMAND", "commands": list(commands)}))
        return 2
    if command == "dashboard":
        return invoke("tools/dashboard.py", rest, executable=sys.executable)
    if command == "workbench":
        return invoke("tools/workbench_cli.py", rest, executable=sys.executable)
    local = {
        "configure": configure,
        "skills": install_skills,
        "queue": queue_command,
        "repair-runtime": repair_runtime,
        "init": initialize,
    }
    # 若用户从系统Python启动核心命令，先切到本项目解释器，避免现场缺依赖。
    selected = python_path()
    if (
        command in local
        and command in {"queue", "repair-runtime"}
        and Path(sys.executable).absolute() != Path(selected).absolute()
    ):
        return invoke("runner.py", argv, executable=selected)
    if command in local:
        return local[command](rest)
    scripts = {
        "setup": "bootstrap.py",
        "doctor": "doctor.py",
        "browser": "browser_service.py",
        "actions": "actions.py",
        "models": "probe_models.py",
        "bugs": "bugs.py",
        "gitee": "gitee_sync.py",
        "credentials": "credentials.py",
        "files": "upload_files.py",
        "review": "review.py",
    }
    if command in scripts:
        if (
            command == "doctor"
            and settings().get("playwright_module")
            and "--playwright-module" not in rest
        ):
            rest.extend(["--playwright-module", settings()["playwright_module"]])
        return invoke("tools/" + scripts[command], rest)
    if command in {"status", "watch"}:
        module_spec = importlib.util.spec_from_file_location(
            "runner_queue_status", ROOT / "tools/queue_status.py"
        )
        module = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(module)
        return module.main(rest, watch=command == "watch")
    return invoke("tools/browser_acceptance.mjs", rest, executable=shutil.which("node") or "node")


def run_cli(argv=None):
    """公开入口只输出稳定错误码，不把阻塞堆栈、输入或本机秘密写到终端。"""
    try:
        return main(argv)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
        code = "LOCAL_COMMAND_FAILED"
        if type(error).__name__ == "Blocked":
            candidate = str(error).split(":", 1)[0]
            if re.fullmatch(r"[A-Z][A-Z_]{1,79}", candidate):
                code = candidate
        print(
            json.dumps(
                {
                    "status": code,
                    "error_type": type(error).__name__,
                    "next_command": [sys.executable, "runner.py", "doctor"],
                }
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(run_cli())
