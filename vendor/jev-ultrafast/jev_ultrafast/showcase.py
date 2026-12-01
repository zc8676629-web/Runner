"""中文实时对比演示：同一页面及目标分别支持人工操作和真实 Jev 决策。"""

import atexit
import hashlib
import json
import os
import secrets
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from .agent import Agent
from .demo import load_environment
from .questions import MAX_STEPS

STATIC = Path(__file__).parent / "static" / "showcase"
PRESETS = {
    "搜索里斯本的设计型住宿，勾选免费取消，并打开花庭旅舍。": (
        "花庭旅舍",
        "里斯本",
        "设计型",
        True,
    ),
    "搜索哥本哈根的设计型住宿，勾选免费取消，并打开玻璃花房酒店。": (
        "玻璃花房酒店",
        "哥本哈根",
        "设计型",
        True,
    ),
    "搜索里斯本的自然型住宿，并打开山岚旅居。": ("山岚旅居", "里斯本", "自然型", None),
}


def verify(goal, observed):
    """按目标检查酒店或阅读页面的实际最终状态，记录独立于 DONE 的结果。"""
    if not isinstance(observed, dict):
        return {"passed": None, "observed": observed}
    if goal == "打开阅读室中讲解如何用有限选项控制浏览器的文章。":
        return {
            "passed": observed.get("view") == "article" and observed.get("article") == "choices",
            "observed": observed,
        }
    expected = PRESETS.get(goal)
    if expected is None:
        return {"passed": None, "observed": observed}
    name, city, category, free = expected
    checks = {
        "detail": observed.get("view") == "detail",
        "name": (observed.get("selected") or {}).get("name") == name,
        "city": observed.get("query") == city and observed.get("searched") is True,
        "category": observed.get("category") == category,
    }
    if free is not None:
        checks["free"] = observed.get("free") is free
    return {"passed": all(checks.values()), "checks": checks, "observed": observed}


class Showcase:
    """管理一个访客的演示 Agent、页面与操作记录。"""

    def __init__(self, origin, agent_factory=Agent):
        self.origin = origin
        self.agent_factory = agent_factory
        self.agent = None
        self.run_id = None
        self.seed = "original"
        self.identity = None
        self.verification = None
        self.lock = threading.Lock()

    def snapshot(self):
        """读取展示状态及已保存的决策信息。"""
        state = (
            self.agent.snapshot()
            if self.agent
            else {
                "page": None,
                "status": "idle",
                "history": [],
                "decision": None,
            }
        )
        return {
            **state,
            "run_id": self.run_id,
            "seed": self.seed,
            "text_model": os.environ.get("TEXT_MODEL", "未配置"),
            "text_reasoning": os.environ.get("TEXT_MODEL_REASONING", "未配置"),
            "max_steps": MAX_STEPS,
            "mode": "live",
            "identity": self.identity,
            "verification": self.verification,
            "fixture_sha256": hashlib.sha256((STATIC / "fixture.html").read_bytes()).hexdigest(),
            "policy_sha256": hashlib.sha256(
                Path(__file__).with_name("agent.py").read_bytes()
            ).hexdigest(),
        }

    def close(self):
        if self.agent:
            self.agent.close()
            self.agent = None

    def command(self, name, body):
        """处理开始、预测、执行和自动推进等命令。"""
        if name == "reset":
            goal = body.get("goal")
            scenario = body.get("scenario", "travel")
            seed = body.get("seed", "original")
            if not isinstance(goal, str) or not 1 <= len(goal.strip()) <= 2000:
                raise ValueError("请输入 1 至 2000 字的任务目标")
            if scenario not in {"travel", "research"} or seed not in {"original", "reverse"}:
                raise ValueError("无效的演示场景或排列")
            self.close()
            self.run_id = str(uuid.uuid4())
            self.seed = seed
            self.identity = {"goal": goal.strip(), "scenario": scenario, "seed": seed}
            self.verification = None
            self.agent = self.agent_factory(
                f"{self.origin}/fixture.html?scenario={scenario}&seed={seed}",
                goal.strip(),
                screenshots=True,
            )
            self.agent.state["scenario"] = scenario
        elif name in {"predict", "act", "tick"}:
            if self.agent is None:
                raise ValueError("请先开始一轮 Jev 演示")
            self.agent.command(name, body)
            if self.agent.state["status"] == "done":
                observed = self.agent.browser.evaluate("window.demoState?.()")
                self.verification = verify(self.identity["goal"], observed)
        else:
            raise ValueError("不支持的操作")
        return self.snapshot()


def handler_for(showcase, token):
    class Handler(BaseHTTPRequestHandler):
        def send(self, status, body, mime="application/json; charset=utf-8"):
            data = body if isinstance(body, bytes) else body.encode()
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                "style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; "
                "frame-src 'self'; frame-ancestors 'self'; object-src 'none'; base-uri 'none'",
            )
            self.end_headers()
            self.wfile.write(data)

        def local(self):
            return self.headers.get("Host") == urlparse(showcase.origin).netloc

        def do_GET(self):
            if not self.local():
                return self.send(403, '{"error":"仅允许本机访问"}')
            route = urlparse(self.path).path
            if route == "/api/state":
                with showcase.lock:
                    return self.send(200, json.dumps(showcase.snapshot(), ensure_ascii=False))
            files = {
                "/": ("index.html", "text/html"),
                "/app.js": ("app.js", "text/javascript"),
                "/style.css": ("style.css", "text/css"),
                "/fixture.html": ("fixture.html", "text/html"),
            }
            if route not in files:
                return self.send(404, '{"error":"页面不存在"}')
            name, mime = files[route]
            return self.send(
                200,
                (STATIC / name).read_text().replace("__TOKEN__", token),
                mime + "; charset=utf-8",
            )

        def do_POST(self):
            if (
                not self.local()
                or self.headers.get("X-Demo-Token") != token
                or self.headers.get("Origin") not in (None, showcase.origin)
            ):
                return self.send(403, '{"error":"本机请求验证失败"}')
            if not showcase.lock.acquire(blocking=False):
                return self.send(409, '{"error":"当前操作仍在执行，请等待完成，不要重复提交"}')
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 16384:
                    raise ValueError("请求长度无效")
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError("请求格式无效")
                state = showcase.command(urlparse(self.path).path.removeprefix("/api/"), body)
                return self.send(200, json.dumps(state, ensure_ascii=False))
            except (ValueError, RuntimeError, TimeoutError) as error:
                return self.send(400, json.dumps({"error": str(error)}, ensure_ascii=False))
            except Exception:
                return self.send(
                    500, '{"error":"执行异常，已停止；请查看当前页面，不会自动重试操作"}'
                )
            finally:
                showcase.lock.release()

        def log_message(self, *_args):
            pass

    return Handler


def main():
    load_environment()
    port = int(os.environ.get("JEV_SHOWCASE_PORT", "8767"))
    origin = f"http://127.0.0.1:{port}"
    showcase = Showcase(origin)
    atexit.register(showcase.close)
    server = ThreadingHTTPServer(
        ("127.0.0.1", port), handler_for(showcase, secrets.token_urlsafe(32))
    )
    print(f"Jev 中文实时演示：{origin}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        showcase.close()
        server.server_close()


if __name__ == "__main__":
    main()
