"""为已连接的 Playwright MCP 准备本机取件站及私有 pump 文件。

启动本工具后，用现有 MCP 的 browser_run_code_unsafe(filename=...) 执行所生成文件。
本工具不调用 MCP、不连接 Chrome；关闭本工具只关闭取件站，不关闭浏览器。
"""

import argparse
import json
import os
import re
import shutil
import signal
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "execution-runtime"))

from runner_core.mcp_session import McpSessionBroker  # noqa: E402 - 先定位本包规范运行目录


def private_json(path, value):
    """私有状态先写临时文件再原子改名，配置中含本机随机 token。"""
    private_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def private_text(path, text):
    """创建仅本人可读写的输出，不把会话 token 放入可共享源码。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    os.replace(temporary, path)


def pump_source(config, *, bootstrap=None):
    """组合规范函数，MCP 与 worker 共用原生动作及固定页后台能力。"""
    native = (ROOT / "execution-runtime/native-action.mjs").read_text()
    pump = (ROOT / "execution-runtime/mcp-session-pump.mjs").read_text()
    policy = (ROOT / "execution-runtime/chrome-download-policy.mjs").read_text()
    background = policy[policy.index("export async function enablePinnedBackgroundExecution(") :]
    for source, function in (
        (native, "executeNativeAction"),
        (pump, "pumpMcpSession"),
        (background, "enablePinnedBackgroundExecution"),
    ):
        if source.count("export async function " + function) != 1:
            raise ValueError("MCP_PUMP_SOURCE_CONTRACT_CHANGED")
    native = native.replace("export async function", "async function", 1)
    pump = pump.replace("export async function", "async function", 1)
    if background.count("export function guardPinnedDialogs(") != 1:
        raise ValueError("MCP_PUMP_SOURCE_CONTRACT_CHANGED")
    background = background.replace("export async function", "async function", 1).replace(
        "export function guardPinnedDialogs", "function guardPinnedDialogs", 1
    )
    screenshot = (ROOT / "execution-runtime/screenshot_queue.mjs").read_text()
    screenshot = screenshot[screenshot.index("export function createScreenshotQueue") :]
    screenshot = screenshot[: screenshot.index("/** Node worker默认注入")]
    screenshot = screenshot.replace("export function", "function", 1)
    capture = (ROOT / "execution-runtime/evidence_capture.mjs").read_text()
    capture = capture.replace("export const ", "const ").replace("export function ", "function ")
    handoff = (ROOT / "execution-runtime/page_handoff.mjs").read_text()
    if handoff.count("export function createPageHandoff") != 1:
        raise ValueError("MCP_PAGE_HANDOFF_SOURCE_CONTRACT_CHANGED")
    handoff_import = "import fs from 'node:fs/promises';\n"
    handoff_guard = (
        "const safety = await fs.readFile(\n"
        "      new URL('./runner_core/entry_guard_page.js', import.meta.url),\n"
        "      'utf8',\n"
        "    );"
    )
    if handoff.count(handoff_import) != 1 or handoff.count(handoff_guard) != 1:
        raise ValueError("MCP_PAGE_HANDOFF_GUARD_CONTRACT_CHANGED")
    # MCP 接受的是函数表达式，无法使用模块 import 和 import.meta；预先固定同一安全检查源码。
    guard_source = (ROOT / "execution-runtime/runner_core/entry_guard_page.js").read_text()
    handoff = handoff.replace(handoff_import, "", 1).replace(
        handoff_guard, "const safety = " + json.dumps(guard_source, ensure_ascii=False) + ";", 1
    )
    handoff = handoff.replace("export function createPageHandoff", "function createPageHandoff", 1)
    popup = (ROOT / "execution-runtime/background-popup.mjs").read_text()
    if popup.count("export function createBackgroundPopup") != 1:
        raise ValueError("MCP_BACKGROUND_POPUP_SOURCE_CONTRACT_CHANGED")
    popup = popup.replace("import crypto from 'node:crypto';\n", "", 1).replace(
        "export function createBackgroundPopup", "function createBackgroundPopup", 1
    ).replace("export { popupCapture };", "", 1)
    loading = (
        "const runtimeConfig = await fetch("
        + json.dumps(bootstrap["endpoint"] + "/mcp/bootstrap")
        + ", {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify("
        + json.dumps({"nonce": bootstrap["nonce"]})
        + ")}).then(r=>{if(!r.ok)throw Error('MCP_BOOTSTRAP_DENIED');return r.json();});\n"
        if bootstrap
        else "const runtimeConfig = " + json.dumps(config, ensure_ascii=False) + ";\n"
    )
    return (
        "async (page) => {\n"
        + native
        + "\n"
        + background
        + "\n"
        + screenshot
        + "\n"
        + capture
        + "\n"
        + handoff
        + "\n"
        + popup
        + "\n"
        + pump
        + "\n"
        + loading
        + "return pumpMcpSession(page, runtimeConfig"
        + ", executeNativeAction, enablePinnedBackgroundExecution, "
        + "createScreenshotQueue, createEvidenceCapture, createPageHandoff, createBackgroundPopup);\n}\n"
    )


def main():
    """校验绑定地址、启动 loopback 取件站，等待明确关闭或会话期限。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--target-id", required=True)
    parser.add_argument("--state-file", required=True)
    parser.add_argument("--pump-file", required=True)
    parser.add_argument("--maximum-minutes", type=int, default=30)
    parser.add_argument("--evidence-root")
    parser.add_argument("--allow-same-origin-navigation", action="store_true")
    parser.add_argument("--native-upload", action="store_true")
    parser.add_argument("--node-executable")
    parser.add_argument("--upload-root")
    parser.add_argument("--page-handoff", action="store_true")
    parser.add_argument("--product", help="允许固定产品已登记的跨站后台交接")
    args = parser.parse_args()
    cross_origin_routes = []
    if args.product:
        from runner_core.projects import load_project

        if not args.page_handoff:
            parser.error("--product 的跨站交接需要 --page-handoff")
        cross_origin_routes = load_project(args.product).config.get("cross_origin_page_handoffs", [])
    parsed = urlsplit(args.url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username:
        parser.error("--url 必须是无账号密码的完整 HTTP(S) 地址")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", args.target_id):
        parser.error("--target-id 格式无效")
    if not 1 <= args.maximum_minutes <= 720:
        parser.error("--maximum-minutes 必须为 1～720")
    upload_bridge = None
    if args.native_upload:
        node = shutil.which(args.node_executable or "node")
        if not node or not args.upload_root:
            parser.error("启用原生上传必须提供 --upload-root，且本机Node可执行程序可用")
        upload_bridge = {
            "node_executable": str(Path(node).resolve()),
            "helper_path": str(ROOT / "execution-runtime/mcp-native-upload-helper.mjs"),
            "output_root": str(Path(args.upload_root).resolve()),
        }
    elif args.node_executable or args.upload_root:
        parser.error("--node-executable/--upload-root 必须与 --native-upload 一起使用")
    state_path, pump_path = Path(args.state_file).resolve(), Path(args.pump_file).resolve()
    if state_path == pump_path:
        parser.error("状态文件与 pump 文件必须不同")
    if state_path.exists():
        previous = json.loads(state_path.read_text())
        try:
            os.kill(previous["pid"], 0)
        except (ProcessLookupError, KeyError):
            pass
        else:
            raise SystemExit("MCP_REUSE_BROKER_ALREADY_RUNNING")
    evidence_root = str(Path(args.evidence_root).resolve()) if args.evidence_root else None
    broker = McpSessionBroker(
        args.url,
        args.target_id,
        evidence_root=evidence_root,
        allow_same_origin_navigation=args.allow_same_origin_navigation,
        project_id=args.product,
        upload_bridge=upload_bridge,
    )
    if upload_bridge and not broker.upload_helper_ready:
        parser.error("当前包原生上传helper能力探测失败，未启动浏览器取件站")
    server = broker.server()
    port = server.server_address[1]
    config = {
        "endpoint": f"http://127.0.0.1:{port}",
        "token": broker.token,
        "url": args.url,
        "target_id": args.target_id,
        "maximum_ms": args.maximum_minutes * 60000,
        "evidence_root": evidence_root,
        "path_separator": os.sep,
        "allow_same_origin_navigation": args.allow_same_origin_navigation,
        "capture_options": {"anchors": []},
        "upload_proxy": bool(upload_bridge),
        "native_range_keys": True,
        "page_handoff": args.page_handoff,
        "page_handoff_project": args.product,
        "cross_origin_routes": cross_origin_routes,
    }
    state = {
        "pid": os.getpid(),
        "port": port,
        "token": broker.token,
        "transport": "existing_mcp_page",
        "url": args.url,
        "target_id": args.target_id,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "capabilities": ["native_act", "pinned_page", "mcp_reused_connection"],
    }
    if evidence_root:
        state["evidence_root"] = evidence_root
        state["capabilities"].append("screenshot_async")
    private_json(state_path, state)
    private_text(pump_path, pump_source(config, bootstrap=broker.configure_bootstrap(config)))
    ending = threading.Event()

    def shutdown(*_):
        broker.stop()
        ending.set()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    print(
        json.dumps(
            {
                "status": "awaiting_existing_mcp_pump",
                "port": port,
                "session_file": str(state_path),
                "pump_file": str(pump_path),
                "new_cdp_connections": 0,
                "model_calls": 0,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    try:
        for _ in range(args.maximum_minutes * 60 + 10):
            if ending.wait(1) or broker.closed:
                break
    finally:
        broker.stop()
        server.shutdown()
        server.server_close()
        private_json(state_path, {**state, "status": "stopped"})


if __name__ == "__main__":
    main()
