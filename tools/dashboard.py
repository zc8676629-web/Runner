"""提供本机只读看板。仅用 Python 标准库，复用 Runner 队列状态和事件。"""

import argparse
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from dashboard_data import DashboardData

ROOT = Path(__file__).resolve().parents[1]
ASSETS = Path(__file__).with_name("dashboard_ui")
FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
    "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8"),
}


class DashboardHandler(BaseHTTPRequestHandler):
    """仅服务固定静态资源，以及已登记队列中的只读状态接口。"""

    def log_message(self, format, *args):
        """看板轮询不占用终端输出。"""

    def send_content(self, status, content, content_type):
        """限制资源来源，避免缓存本机业务运行信息。"""
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'self'; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
        )
        self.end_headers()
        self.wfile.write(content)

    def send_json(self, value, status=200):
        """以 JSON 传输看板筛选后的数据。"""
        self.send_content(
            status, json.dumps(value, ensure_ascii=False).encode(), "application/json; charset=utf-8"
        )

    def do_GET(self):
        """校验本机访问地址并处理固定的两个读取接口。"""
        port = self.server.server_port
        if self.headers.get("Host") not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            return self.send_json({"error": "LOCAL_HOST_REQUIRED"}, 403)
        url = urlsplit(self.path)
        if url.path in FILES:
            name, content_type = FILES[url.path]
            return self.send_content(200, (ASSETS / name).read_bytes(), content_type)
        if url.path == "/api/overview":
            return self.send_json(self.server.data.overview())
        if url.path == "/api/task":
            params = parse_qs(url.query)
            details = self.server.data.detail(
                params.get("queue", [""])[0], params.get("task", [""])[0]
            )
            if details is not None:
                return self.send_json(details)
        return self.send_json({"error": "NOT_FOUND"}, 404)


def main(argv=None):
    """启动只读监控服务，打印访问地址，由使用者自行打开。"""
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument(
        "--root", type=Path, action="append", help="队列目录或其上级；可重复指定"
    )
    parser.add_argument("--port", type=int, default=8765, help="本机端口，0 表示自动分配")
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("端口范围为 0 至 65535")
    if args.root and any(not root.is_dir() for root in args.root):
        parser.error("--root 必须是已有目录")
    roots = args.root or [ROOT / "local/queues"]
    try:
        server = HTTPServer(("127.0.0.1", args.port), DashboardHandler)
    except OSError:
        parser.exit(2, "看板端口无法绑定，请用 --port 0 自动分配端口。\n")
    with server:
        server.data = DashboardData(roots)
        print(f"Runner 运行看板  http://127.0.0.1:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
