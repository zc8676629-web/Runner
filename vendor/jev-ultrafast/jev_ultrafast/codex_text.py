"""通过已有订阅客户端请求结构化文字结果。

只有显式调用 generate 才发起推理；连接、响应与超时检查在本模块完成。"""

import atexit
import json
import os
import select
import shutil
import subprocess
import tempfile
import threading
import time
from collections import deque

SCHEMA = {
    "type": "object",
    "properties": {"text": {"type": ["string", "null"]}},
    "required": ["text"],
    "additionalProperties": False,
}


class CodexTextClient:
    """封装已配置订阅客户端的请求与结构化文字响应。"""

    def __init__(self):
        self.process = None
        self.buffer = b""
        self.sequence = 0
        self.lock = threading.Lock()
        self.events = deque()

    def close(self):
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=3)
        self.process = None
        self.buffer = b""
        self.events.clear()

    def send(self, message):
        self.process.stdin.write((json.dumps(message) + "\n").encode())
        self.process.stdin.flush()

    def receive(self, deadline):
        while b"\n" not in self.buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Codex text helper timed out; no text entered.")
            ready, _, _ = select.select([self.process.stdout], [], [], remaining)
            if not ready:
                raise TimeoutError("Codex text helper timed out; no text entered.")
            data = os.read(self.process.stdout.fileno(), 65536)
            if not data:
                raise RuntimeError("Codex text connection ended; no text entered.")
            self.buffer += data
        line, self.buffer = self.buffer.split(b"\n", 1)
        return json.loads(line)

    def request(self, method, params, deadline):
        self.sequence += 1
        request_id = self.sequence
        self.send({"id": request_id, "method": method, "params": params})
        while True:
            message = self.receive(deadline)
            if message.get("id") != request_id:
                self.events.append(message)
                continue
            if "error" in message:
                raise RuntimeError(
                    f"Codex rejected {method}: {message['error'].get('message', 'request rejected')}"
                )
            return message["result"]

    def start(self, deadline):
        if self.process is not None and self.process.poll() is None:
            return
        executable = os.environ.get("CODEX_BINARY") or shutil.which("codex")
        if not executable:
            raise RuntimeError("Codex CLI is missing; log in using the installed Codex app first.")
        options = {
            "features.shell_tool": False,
            "features.unified_exec": False,
            "features.shell_snapshot": False,
            "features.hooks": False,
            "features.multi_agent": False,
            "agents.enabled": False,
            "apps._default.enabled": False,
            "web_search": "disabled",
            "mcp_servers": {},
            "tools.view_image": False,
            "project_doc_max_bytes": 0,
            "history.persistence": "none",
            "skills.max_context_tokens": 1,
            "features.plugins": False,
            "features.apps": False,
            "features.memories": False,
            "features.goals": False,
            "features.code_mode.enabled": False,
            "forced_login_method": "chatgpt",
        }
        command = [executable, "app-server", "--stdio"]
        for key, value in options.items():
            command.extend(["-c", f"{key}={json.dumps(value)}"])
        self.process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=tempfile.gettempdir(),
        )
        self.buffer = b""
        self.request(
            "initialize",
            {
                "clientInfo": {"name": "jev_text_helper", "version": "0.1.0"},
                "capabilities": {"experimentalApi": True},
            },
            deadline,
        )
        self.send({"method": "initialized", "params": {}})

    def generate(self, context, instructions):
        """发送显式文字任务并验证返回结构，不参与浏览器目标选择。"""
        effort = os.environ.get("TEXT_MODEL_REASONING", "none")
        if effort != "none":
            raise ValueError("This subscription helper requires TEXT_MODEL_REASONING=none.")
        return self._generate(
            context,
            instructions,
            SCHEMA,
            model=os.environ.get("TEXT_MODEL", "gpt-6-luna"),
            effort=effort,
            timeout_s=float(os.environ.get("TEXT_MODEL_TIMEOUT", "45")),
        )

    def generate_visual(self, context, instructions, schema, *, image, model, timeout_s):
        """在独立的只读订阅任务中，附一张本机截图并返回结构化视觉判断。"""
        return self._generate(
            context,
            instructions,
            schema,
            image=image,
            model=model,
            effort="low",
            timeout_s=timeout_s,
        )

    def _generate(self, context, instructions, schema, *, model, effort, timeout_s, image=None):
        with self.lock:
            started = time.perf_counter()
            deadline = time.monotonic() + timeout_s
            inputs = [{"type": "text", "text": json.dumps(context, ensure_ascii=False)}]
            if image is not None:
                inputs.append({"type": "localImage", "path": str(image)})
            try:
                self.start(deadline)
                thread = self.request(
                    "thread/start",
                    {
                        "model": model,
                        "cwd": tempfile.gettempdir(),
                        "approvalPolicy": "never",
                        "sandbox": "read-only",
                        "ephemeral": True,
                        "allowProviderModelFallback": False,
                        "environments": [],
                        "selectedCapabilityRoots": [],
                        "runtimeWorkspaceRoots": [],
                        "baseInstructions": "Return only JSON matching the requested schema. No tools.",
                        "developerInstructions": instructions
                        + " Do not call tools, access files, or perform browser actions.",
                    },
                    deadline,
                )
                if thread["model"] != model:
                    raise RuntimeError("Codex changed the requested text model; no text entered.")
                thread_id = thread["thread"]["id"]
                turn_result = self.request(
                    "turn/start",
                    {
                        "threadId": thread_id,
                        "model": model,
                        "effort": effort,
                        "approvalPolicy": "never",
                        "sandboxPolicy": {"type": "readOnly"},
                        "environments": [],
                        "input": inputs,
                        "outputSchema": schema,
                    },
                    deadline,
                )
                turn_id = turn_result["turn"]["id"]
                output, usage, completed = None, None, False
                while not (completed and output is not None and usage is not None):
                    event = self.events.popleft() if self.events else self.receive(deadline)
                    method, params = event.get("method"), event.get("params", {})
                    if params.get("threadId") != thread_id:
                        continue
                    if params.get("turnId", turn_id) != turn_id:
                        continue
                    if method in {"item/started", "item/completed"}:
                        item = params["item"]
                        if (
                            item["type"] == "agentMessage"
                            and method == "item/completed"
                            and item.get("phase") in {None, "final_answer"}
                        ):
                            output = item["text"]
                        elif item["type"] not in {
                            "userMessage",
                            "agentMessage",
                            "reasoning",
                            "plan",
                        }:
                            raise RuntimeError(
                                "The text helper tried to use a tool; no text entered."
                            )
                    elif method == "thread/tokenUsage/updated":
                        usage = params["tokenUsage"]["last"]
                    elif method == "turn/completed":
                        turn = params["turn"]
                        if turn["id"] != turn_id:
                            continue
                        if turn["status"] != "completed" or turn.get("error"):
                            error = turn.get("error") or {}
                            raise RuntimeError(
                                f"Codex text generation failed: {error.get('message', turn['status'])}"
                            )
                        completed = True
                if effort == "none" and usage.get("reasoningOutputTokens") != 0:
                    raise RuntimeError(
                        "No verified text-only, zero-reasoning response; no text entered."
                    )
                return output, {
                    "model": model,
                    "provider": "codex-subscription",
                    "reasoning_effort": effort,
                    "latency_ms": round((time.perf_counter() - started) * 1000),
                    "usage": usage,
                }
            except Exception:
                self.close()
                raise


CLIENT = CodexTextClient()
atexit.register(CLIENT.close)
