"""为有限期公网演示管理邀请码、隔离访客、额度和安全响应。

模型 Key 留在后台；访客会话及副作用请求经过认证与次数检查。"""

import json
import re
import secrets
import threading
import time
from datetime import datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from .showcase import STATIC, Showcase


def persistent_invite(path, expires_at, previous=None):
    """在同一开放期复用私有邀请码文件，防止服务重启让分享链接失效。"""
    path = Path(path)
    for candidate in (path, Path(previous) if previous else None):
        if candidate and candidate.is_file():
            try:
                saved = json.loads(candidate.read_text())
                if saved.get("expires_at") == expires_at and re.fullmatch(
                    r"[A-Za-z0-9_-]{32,128}", saved.get("invite", "")
                ):
                    invite = saved["invite"]
                    break
            except (ValueError, TypeError, OSError):
                pass
    else:
        invite = secrets.token_urlsafe(32)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"invite": invite, "expires_at": expires_at}))
    tmp.chmod(0o600)
    tmp.replace(path)
    return invite


class Guests:
    """隔离访客会话并管理开放期限、演示轮次与 Jev 判断额度。"""

    def __init__(
        self,
        factory=Showcase,
        ttl=7200,
        max_runs=100,
        max_decisions=1200,
        expires_at=None,
        ledger=None,
        invite=None,
    ):
        self.factory = factory
        self.deadline = expires_at if expires_at is not None else time.time() + ttl
        self.invite = invite or secrets.token_urlsafe(32)
        self.items = {}
        self.lock = threading.RLock()
        self.execution = threading.Lock()
        self.runs = self.decisions = 0
        self.max_runs, self.max_decisions = max_runs, max_decisions
        self.ledger = Path(ledger) if ledger else None
        if self.ledger and self.ledger.exists():
            counts = json.loads(self.ledger.read_text())
            self.runs, self.decisions = counts["runs"], counts["decisions"]

    def persist(self):
        if self.ledger:
            tmp = self.ledger.with_suffix(".tmp")
            tmp.write_text(json.dumps({"runs": self.runs, "decisions": self.decisions}))
            tmp.chmod(0o600)
            tmp.replace(self.ledger)

    def alive(self):
        return time.time() < self.deadline

    def join(self, invite):
        """校验邀请码和名额后建立访客，不暴露模型凭据。"""
        with self.lock:
            if not self.alive() or not secrets.compare_digest(invite, self.invite):
                return None
            if len(self.items) >= 10:
                return None
            sid = secrets.token_urlsafe(32)
            self.items[sid] = {
                "showcase": self.factory("http://127.0.0.1:8768"),
                "csrf": secrets.token_urlsafe(32),
                "runs": 0,
                "decisions": 0,
            }
            return sid

    def command(self, sid, name, body):
        """串行处理已认证访客命令，并在派发前扣记有限额度。"""
        if not self.execution.acquire(timeout=10):
            raise ValueError("其他体验正在操作，请稍后再试")
        try:
            with self.lock:
                if not self.alive() or sid not in self.items:
                    raise ValueError("体验已到期")
                guest = self.items[sid]
                if name == "reset":
                    if guest["runs"] >= self.max_runs or self.runs >= self.max_runs:
                        raise ValueError("本次体验次数已用完")
                    # Count attempts before dispatch, including failed attempts; never silently retry.
                    guest["runs"] += 1
                    self.runs += 1
                    guest["decisions"] = 0
                elif name in {"tick", "predict"}:
                    if guest["decisions"] >= 12 or self.decisions >= self.max_decisions:
                        raise ValueError("本轮调用次数已用完，请结束本轮体验")
                    guest["decisions"] += 1
                    self.decisions += 1
                self.persist()
            return guest["showcase"].command(name, body)
        finally:
            self.execution.release()

    def close(self):
        """关闭各访客拥有的演示资源。"""
        for guest in self.items.values():
            guest["showcase"].close()


def handler_for(guests):
    class Handler(BaseHTTPRequestHandler):
        def send(self, status, body, mime="application/json; charset=utf-8", headers=None):
            data = body if isinstance(body, bytes) else body.encode()
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; frame-src 'self'; connect-src 'self'; object-src 'none'; "
                "base-uri 'none'; frame-ancestors 'self'",
            )
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def identity(self):
            cookie = SimpleCookie()
            try:
                cookie.load(self.headers.get("Cookie", ""))
            except Exception:
                return None
            sid = cookie.get("jev_guest")
            return sid.value if sid and sid.value in guests.items and guests.alive() else None

        def do_GET(self):
            route = urlsplit(self.path)
            invite = parse_qs(route.query).get("invite", [""])[0]
            page_headers = {}
            sid = self.identity()
            if route.path == "/" and invite:
                if not guests.alive():
                    return self.send(403, "<h1>本次体验已到期</h1>", "text/html; charset=utf-8")
                if not secrets.compare_digest(invite, guests.invite):
                    return self.send(
                        403,
                        "<h1>邀请链接不正确，请向分享者索取完整链接</h1>",
                        "text/html; charset=utf-8",
                    )
                sid = sid or guests.join(invite)
                if not sid:
                    return self.send(
                        403,
                        "<h1>本次体验的 10 个访客名额已满</h1>"
                        "<p>已加入的访客可使用原浏览器继续体验。</p>",
                        "text/html; charset=utf-8",
                    )
                secure = (
                    "; Secure"
                    if (
                        self.headers.get("X-Forwarded-Proto") == "https"
                        or not self.headers.get("Host", "").startswith("127.0.0.1:")
                    )
                    else ""
                )
                remaining = max(0, int(guests.deadline - time.time()))
                # Serve directly: retaining the invite in the address bar makes forwarded URLs usable.
                page_headers["Set-Cookie"] = (
                    f"jev_guest={sid}; HttpOnly; SameSite=Lax; Max-Age={remaining}; Path=/{secure}"
                )
            if route.path == "/fixture.html":
                # Public static fixture only; every model and state endpoint still requires an invitation.
                return self.send(
                    200, (STATIC / "fixture.html").read_text(), "text/html; charset=utf-8"
                )
            if not sid:
                return self.send(
                    403,
                    "<h1>这个地址缺少体验邀请码</h1>"
                    "<p>请让分享者点击页面上的“复制体验链接”，发送包含 ?invite= 的完整链接。</p>"
                    "<p>打开完整链接后即可使用，无需配置模型 Key。</p>",
                    "text/html; charset=utf-8",
                )
            guest = guests.items[sid]
            if route.path == "/api/state":
                return self.send(200, json.dumps(guest["showcase"].snapshot(), ensure_ascii=False))
            files = {
                "/": ("index.html", "text/html"),
                "/app.js": ("app.js", "text/javascript"),
                "/style.css": ("style.css", "text/css"),
                "/fixture.html": ("fixture.html", "text/html"),
            }
            if route.path not in files:
                return self.send(404, '{"error":"页面不存在"}')
            filename, mime = files[route.path]
            page = (STATIC / filename).read_text().replace("__TOKEN__", guest["csrf"])
            if filename == "index.html":
                until = datetime.fromtimestamp(guests.deadline, ZoneInfo("Asia/Shanghai")).strftime(
                    "%m月%d日 %H:%M"
                )
                notice = (
                    '<section style="padding:16px 20px;margin-bottom:24px;background:#f0f4ed;'
                    'border:1px solid #a5baa0;border-radius:8px"><strong>共享体验 · 有效至 '
                    + until
                    + "（北京时间）</strong><p>"
                    + f"全体合计最多 {guests.max_runs} 轮完整演示、{guests.max_decisions:,} 次 Jev 判断，"
                    "单人可使用剩余额度；每轮最多 12 次判断。"
                    "选择“人工操作”可亲手操作并计时；选择“Jev 操作”，开始后点击“自动运行”。"
                    "模型 Key 保存在后台，无需配置。</p>"
                    '<div style="display:flex;gap:12px;flex-wrap:wrap;align-items:center">'
                    '<label for="share-link">转发给他人：</label>'
                    f'<input id="share-link" readonly value="/?invite={guests.invite}" '
                    'style="flex:1;min-width:240px;padding:10px" aria-label="完整体验链接">'
                    '<button id="copy-share-link" type="button">复制体验链接</button></div></section>'
                )
                page = page.replace("<main>", "<main>" + notice, 1)
            return self.send(200, page, mime + "; charset=utf-8", page_headers)

        def do_POST(self):
            sid = self.identity()
            if not sid:
                return self.send(403, '{"error":"体验已过期或未授权"}')
            guest = guests.items[sid]
            origin = self.headers.get("Origin", "")
            host = self.headers.get("Host", "")
            allowed = {"https://" + host}
            origin_file = Path("artifacts/shared-live-showcase/public-origin.txt")
            if origin_file.is_file():
                allowed.add(origin_file.read_text().strip())
            if host.startswith("127.0.0.1:"):
                allowed.add("http://" + host)
            if origin not in allowed or not secrets.compare_digest(
                self.headers.get("X-Demo-Token", ""), guest["csrf"]
            ):
                return self.send(403, '{"error":"请求验证失败"}')
            route = urlsplit(self.path).path
            if route not in {"/api/reset", "/api/predict", "/api/act", "/api/tick"}:
                return self.send(404, '{"error":"操作不存在"}')
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 16384:
                    raise ValueError("请求过长")
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError("请求格式无效")
                state = guests.command(sid, route.rsplit("/", 1)[1], body)
                self.send(200, json.dumps(state, ensure_ascii=False))
            except (ValueError, RuntimeError, TimeoutError) as error:
                self.send(400, json.dumps({"error": str(error)}, ensure_ascii=False))
            except Exception:
                self.send(500, '{"error":"执行失败，已停止，不会重放操作"}')

        def log_message(self, *_args):
            pass  # Invite and session secrets must not be written to access logs.

    return Handler


def main():
    import os

    expiry = os.environ.get("JEV_SHARE_EXPIRES_AT")
    runtime = Path("artifacts/shared-live-showcase")
    runtime.mkdir(parents=True, exist_ok=True)
    deadline = float(expiry) if expiry else time.time() + 7200
    invite = persistent_invite(
        runtime / "invitation-secret.json", deadline, runtime / "previous-invitation.json"
    )
    guests = Guests(expires_at=deadline, ledger=runtime / "quota-ledger.json", invite=invite)
    server = ThreadingHTTPServer(("127.0.0.1", 8768), handler_for(guests))
    invitation = runtime / "invitation.json"
    invitation.write_text(
        json.dumps(
            {
                "invite": guests.invite,
                "expires_at": guests.deadline,
                "max_runs": guests.max_runs,
                "max_decisions": guests.max_decisions,
            },
            ensure_ascii=False,
        )
    )
    os.chmod(invitation, 0o600)
    server.timeout = 1
    print("共享体验后台已就绪：仅监听本机 127.0.0.1:8768，尚未对外开放", flush=True)
    try:
        while guests.alive():
            server.handle_request()
    except KeyboardInterrupt:
        pass
    finally:
        guests.close()
        server.server_close()
        invitation.unlink(missing_ok=True)
