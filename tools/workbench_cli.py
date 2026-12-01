"""为项目、Bug 草稿、规范和人工提交提供与工作台共用的命令行入口。"""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from workbench import casebooks, documents, gitee_bug
from workbench.remote import GiteeWorkspace
from workbench.store import Store, WorkspaceError

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "tools/workbench"
ENV = ROOT / "local/workbench-python"
MCP_ENV = ROOT / "local/workbench-mcp-python"
DEFAULT_DATA = ROOT / "local/workbench"
DEFAULT_ASSETS = ROOT / "local/workbench-ui"


def setup():
    """安装工作台锁定依赖并在本机构建界面。"""
    if not shutil.which("uv") or not shutil.which("npm"):
        raise WorkspaceError("安装工作台需要 uv 和 npm")
    commands = [
        ["uv", "sync", "--locked", "--project", str(BACKEND), "--python", "3.12"],
        ["npm", "ci", "--no-audit", "--no-fund"],
        ["npm", "run", "build:workbench"],
    ]
    env = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(ENV)}
    for command in commands:
        subprocess.run(command, cwd=ROOT, env=env, check=True)
    return {"status": "WORKBENCH_READY"}


def commands():
    """声明智能体与使用者所需的可复用本机命令。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA)
    sub = parser.add_subparsers(dest="command", required=True)
    launch = sub.add_parser("serve", help="启动本机工作台")
    launch.add_argument("--port", type=int, default=8766)
    launch.add_argument("--assets", type=Path, default=DEFAULT_ASSETS)
    launch.add_argument("--root", type=Path, action="append")
    sub.add_parser("setup", help="构建工作台并安装锁定依赖")
    sub.add_parser("mcp-setup", help="安装本机工作台 MCP 的锁定依赖")
    mcp = sub.add_parser("mcp", help="通过标准输入输出提供本机工作台 MCP")
    mcp.add_argument("--port", type=int, default=8766, choices=range(1, 65536), metavar="PORT")
    sub.add_parser("projects", help="列出项目及 ID")
    test = sub.add_parser("test-set-add", help="把已准备路线存入项目测试集")
    test.add_argument("--project", required=True)
    test.add_argument("--title", required=True)
    for option in ("--spec", "--release", "--authorization"):
        test.add_argument(option, type=Path, required=True)
    staged = sub.add_parser("test-set-stage", help="把待绑定环境的完整路线存入测试集")
    staged.add_argument("--project", required=True)
    staged.add_argument("--design", type=Path, required=True)
    bound = sub.add_parser("test-set-bind", help="为测试集路线补齐执行计划或目标站点样本")
    bound.add_argument("--project", required=True)
    bound.add_argument("--test", required=True)
    for option in ("--spec", "--release"):
        bound.add_argument(option, type=Path, required=True)
    bound.add_argument("--authorization", type=Path, help="线上路线可在工作台确认后授权")
    bound.add_argument("--target-sample", action="store_true", help="为已有路线补充另一站点的样本")
    delivery = sub.add_parser("verify-delivery", help="交付前回读平台批次、派发和任务详情")
    delivery.add_argument("--project", required=True)
    delivery.add_argument("--queue", type=Path, action="append", default=[])
    delivery.add_argument("--port", type=int, default=8766, choices=range(1, 65536), metavar="PORT")
    create = sub.add_parser("create-project", help="新建测试项目")
    create.add_argument("--name", required=True)
    create.add_argument("--product", required=True)
    create.add_argument("--environment", default="")
    for name in ("document-info", "document-content", "save-document"):
        item = sub.add_parser(name)
        item.add_argument("--project", required=True)
        item.add_argument("--kind", required=True, choices=documents.TABS)
        if name == "save-document":
            item.add_argument("--base", required=True, help="从 document-info 读取的版本")
            item.add_argument("--file", type=Path, required=True, help="渲染器生成的临时 HTML")
    for name in (
        "bind-casebook",
        "link-queue",
        "add-source",
        "draft",
        "save-draft",
        "rules",
        "save-rules",
        "add-image",
        "submit",
        "reconcile",
        "bind-gitee",
        "bugs",
    ):
        item = sub.add_parser(name)
        item.add_argument("--project", required=True)
        if name == "link-queue":
            item.add_argument("--queue", type=Path, required=True)
            item.add_argument("--source", default="")
            item.add_argument("--name", help="填写本批要完成的测试目标")
        if name == "add-source":
            item.add_argument("--root", type=Path, required=True)
        if name in {"draft", "save-draft", "submit", "reconcile"}:
            item.add_argument("--bug", required=True)
        if name in {"save-draft", "save-rules", "add-image", "bind-gitee", "bind-casebook"}:
            item.add_argument("--file", type=Path, required=True)
        if name in {"save-draft", "save-rules", "submit"}:
            item.add_argument("--revision", type=int, required=True)
        if name == "submit":
            item.add_argument("--assignee", help="本次提交的项目成员 ID，或 none")
            item.add_argument("--priority", type=int, choices=range(5), help="本次提交的优先级")
            item.add_argument("--execute", action="store_true", help="人工确认后提交当前保存版本")
    return parser


def serve(args, argv):
    """用单进程服务共享队列采样器，绑定本机回环地址。"""
    try:
        import uvicorn
    except ImportError:
        executable = ENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if not executable.is_file():
            raise WorkspaceError("请先运行 python3 runner.py workbench setup")
        return subprocess.call([str(executable), __file__, *argv], cwd=ROOT)
    from workbench.server import create_app

    if not (args.assets / "index.html").is_file():
        raise WorkspaceError("前端构建不存在，请先运行 python3 runner.py workbench setup")
    if not 1 <= args.port <= 65535:
        raise WorkspaceError("端口范围为 1 至 65535")
    print(f"Runner 测试工作台  http://127.0.0.1:{args.port}/", flush=True)
    uvicorn.run(
        create_app(Store(args.data_dir), args.assets, roots=args.root),
        host="127.0.0.1",
        port=args.port,
        access_log=False,
        log_level="warning",
    )
    return 0


def setup_mcp():
    """在独立本机环境安装 MCP，不替换工作台运行环境。"""
    if not shutil.which("uv"):
        raise WorkspaceError("安装工作台 MCP 需要 uv")
    subprocess.run(
        ["uv", "sync", "--locked", "--extra", "mcp", "--project", str(BACKEND), "--python", "3.12"],
        cwd=ROOT,
        env={**os.environ, "UV_PROJECT_ENVIRONMENT": str(MCP_ENV)},
        check=True,
    )
    return {"status": "WORKBENCH_MCP_READY"}


def serve_mcp(args, argv):
    """启动 stdio MCP，只在标准输出传输协议消息。"""
    if Path(sys.prefix).resolve() != MCP_ENV.resolve():
        executable = MCP_ENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if not executable.is_file():
            raise WorkspaceError("请先运行 python3 runner.py workbench mcp-setup")
        os.execv(str(executable), [str(executable), __file__, *argv])
    from workbench.mcp_server import make_server

    make_server(args.port).run("stdio")
    return 0


def run(args):
    """运行项目级本地命令，通过进入交互确认的明确操作才提交 Gitee。"""
    command = args.command
    if command == "verify-delivery":
        from workbench.delivery import verify_delivery

        return verify_delivery(args.project, port=args.port, paths=args.queue)
    store = Store(args.data_dir)
    if command == "projects":
        return store.projects()
    if command in {"test-set-add", "test-set-stage", "test-set-bind"}:
        sys.path.insert(0, str(ROOT / "execution-runtime"))
        from workbench.test_set import TestSet

        tests = TestSet(store)
        if command == "test-set-stage":
            return tests.stage(args.project, json.loads(args.design.read_text(encoding="utf-8")))
        spec = json.loads(args.spec.read_text(encoding="utf-8"))
        authorization = json.loads(args.authorization.read_text(encoding="utf-8")) if args.authorization else None
        if command == "test-set-bind":
            if args.target_sample:
                if authorization is not None:
                    raise WorkspaceError("目标站样本的执行授权在工作台确认")
                return tests.bind_target_sample(args.project, args.test, spec, args.release)
            return tests.bind(args.project, args.test, spec, args.release, authorization)
        return tests.add(args.project, args.title, spec, args.release, authorization)
    if command == "create-project":
        return store.create_project(args.name, args.product, args.environment)
    if command in {"document-info", "document-content", "save-document"}:
        if command == "save-document":
            if args.file.stat().st_size > documents.MAX_BYTES:
                raise WorkspaceError("项目文档超过 100 MiB", 413)
            return documents.publish(
                store, args.project, args.kind, args.file.read_text(encoding="utf-8-sig"), args.base
            )
        item = documents.current(store, args.project, args.kind)
        if command == "document-info":
            return documents.info(item, args.project, args.kind)
        if item["content"] is None:
            raise WorkspaceError("当前项目还没有该文档", 404)
        return item["content"]
    if command == "bind-casebook":
        return casebooks.bind(store, args.project, args.file)
    if command == "link-queue":
        store.link_queue(args.project, args.queue, args.source, title=args.name)
        return {"linked": True}
    if command == "add-source":
        store.add_source(args.project, args.root)
        return {"linked": True}
    if command == "draft":
        return store.bug(args.project, args.bug)
    if command == "save-draft":
        return store.save_bug(
            args.project, args.bug, args.revision, json.loads(args.file.read_text(encoding="utf8"))
        )
    if command == "rules":
        row = store.project(args.project)
        return {"template": row["template"], "version": row["template_version"]}
    if command == "save-rules":
        row = store.save_template(args.project, args.revision, args.file.read_text(encoding="utf8"))
        return {"template": row["template"], "version": row["template_version"]}
    if command == "add-image":
        if args.file.stat().st_size > gitee_bug.MAX_BYTES:
            raise WorkspaceError("单张图片最多 25 MiB")
        sha = store.save_asset(args.project, args.file.read_bytes())
        return {"image": f"![截图](runner-asset:{sha})"}
    if command == "bugs":
        return {"drafts": store.bugs(args.project), "gitee": store.issues(args.project)}
    remote = GiteeWorkspace(store)
    if command == "bind-gitee":
        return remote.bind(args.project, json.loads(args.file.read_text(encoding="utf8")))
    if command == "reconcile":
        return remote.reconcile(args.project, args.bug)
    assignment = (
        {"assignee": args.assignee, "priority": args.priority}
        if args.assignee is not None or args.priority is not None
        else None
    )
    preview = remote.preview(args.project, args.bug, args.revision, assignment=assignment)
    confirmation = preview.pop("confirmation")
    if not args.execute:
        return {**preview, "status": "PREVIEW"}
    if not sys.stdin.isatty():
        raise WorkspaceError("请在终端打开交互模式，亲自核对并确认本次提交")
    print(json.dumps(preview, ensure_ascii=False, indent=2), flush=True)
    answer = input("确认上传列出的截图并向上面的父项创建 Bug？输入「提交」继续：")
    if answer != "提交":
        return {"status": "CANCELLED"}
    return remote.submit(
        args.project,
        args.bug,
        args.revision,
        confirmation,
        assignment=assignment,
        approval_source="用户在 Runner 终端输入「提交」，批准上传当前版本图片并创建 Bug",
    )


def main(argv=None):
    """显示帮助，并以 JSON 输出本机结果以及错误说明。"""
    argv = list(sys.argv[1:] if argv is None else argv)
    args = commands().parse_args(argv)
    try:
        if args.command == "serve":
            return serve(args, argv)
        if args.command == "mcp":
            return serve_mcp(args, argv)
        if args.command == "mcp-setup":
            print(json.dumps(setup_mcp(), ensure_ascii=False))
            return 0
        if args.command in {"add-image", "submit", "reconcile"}:
            executable = ENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            if executable.is_file() and Path(sys.prefix).resolve() != ENV.resolve():
                return subprocess.call([str(executable), __file__, *argv], cwd=ROOT)
        result = setup() if args.command == "setup" else run(args)
        if args.command == "document-content":
            sys.stdout.write(result)
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return int(args.command == "verify-delivery" and result["status"] != "VERIFIED")
    except (WorkspaceError, gitee_bug.BugError) as error:
        print(
            json.dumps(
                {
                    "error": GiteeWorkspace.error_message(error)
                    if isinstance(error, gitee_bug.BugError)
                    else str(error)
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    except (OSError, ValueError, subprocess.CalledProcessError):
        print("工作台本机文件或安装命令执行失败", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
