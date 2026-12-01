"""管理接收方本机的持久浏览器 worker，不接管或关闭用户 Chrome。

start 只在没有现有会话且端口空闲时创建一次子进程；status/pin 复用鉴权 RPC。
stop 必须核对本工具的所有权记录、进程启动指纹与会话身份，才发送 SIGTERM。
"""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

try:
    import pwd  # 仅 POSIX 提供；Windows 上 pgrep/lsof 退回路径不可用。
except ImportError:  # pragma: no cover - 仅非 POSIX 解释器
    pwd = None

ROOT = Path(__file__).resolve().parents[1]


class ServiceError(Exception):
    """只携带稳定错误代号；CLI 不回显原始 RPC、配置内容或系统错误。"""

    def public(self):
        return {"status": str(self)}


class WorkerOperationRejected(ServiceError):
    """worker 已收到请求并明确拒绝，和连接不可达、超时分别记录。"""

    def __init__(self, operation, http_status, reason):
        super().__init__("WORKER_OPERATION_REJECTED")
        self.operation, self.http_status, self.reason = operation, http_status, reason

    def public(self):
        return {
            "status": str(self),
            "operation": self.operation,
            "http_status": self.http_status,
            "reason": self.reason,
            "worker_reachable": True,
        }


def _identity_from_lookup(pid):
    """ps 不可执行时的只读退回：pgrep 取命令行、lsof 取属主，启动时间记为 None。

    部分受限环境（宿主沙箱、安全策略）拒绝执行 ps，导致所有会话被误判为外来进程。
    这里只用同机只读探测，仍要求属主与命令行匹配；拿不到任何一项就返回 None，
    保持“无法确认即拒绝”，不因探测手段变化而放宽所有权校验。
    """
    command = None
    try:
        listing = subprocess.run(
            ["pgrep", "-fl", "."],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
            env={**os.environ, "LC_ALL": "C"},
        )
        for line in listing.stdout.splitlines():
            head, _, rest = line.strip().partition(" ")
            if head.isdigit() and int(head) == pid and rest.strip():
                command = rest.strip()
                break
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if not command:
        return None
    try:
        ownership = subprocess.run(
            ["lsof", "-nP", "-a", "-p", str(pid), "-d", "cwd"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
            env={**os.environ, "LC_ALL": "C"},
        )
        uid = None
        for line in ownership.stdout.splitlines()[1:]:
            fields = line.split()
            if len(fields) > 2 and fields[1] == str(pid):
                if fields[2].isdigit():
                    uid = int(fields[2])
                elif pwd is not None:
                    uid = pwd.getpwnam(fields[2]).pw_uid
                break
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return None
    if uid is None:
        return None
    return {"pid": pid, "uid": uid, "started": None, "command": command}


def process_identity(pid):
    """读取 PID 的 uid、启动时间和完整命令；不读取进程环境或认证信息。"""
    try:
        result = subprocess.run(
            ["ps", "-ww", "-p", str(pid), "-o", "uid=", "-o", "lstart=", "-o", "command="],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
            env={**os.environ, "LC_ALL": "C"},
        )
        fields = result.stdout.strip().split(None, 6)
        if result.returncode or len(fields) != 7:
            return None
        return {
            "pid": pid,
            "uid": int(fields[0]),
            "started": " ".join(fields[1:6]),
            "command": fields[6],
        }
    except PermissionError:
        # 只有执行被拒绝才退回探测；其他失败按原行为返回 None。
        return _identity_from_lookup(pid)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def public_url(value):
    """展示页面身份时去掉账号、查询串和片段，避免分享诊断包含 URL 凭据。"""
    try:
        parsed = urllib.parse.urlsplit(value)
        hostname = parsed.hostname or ""
        if ":" in hostname:
            hostname = "[" + hostname + "]"
        netloc = hostname + (":" + str(parsed.port) if parsed.port else "")
        return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))
    except (TypeError, ValueError):
        return None


def tab_address(value):
    """本机核对标签时保留页面路径、常见定位参数和前端路由，隐藏其他参数值。"""
    base = public_url(value)
    if not base:
        return base
    parts = urllib.parse.urlsplit(value)

    def query(raw):
        readable = re.compile(
            r"(?:view|page|tab|mode|section|chapter|id|(?:project|task|case|plan|scheme|item|chapter)[_-]?id)",
            re.I,
        )
        visible = []
        for key, val in urllib.parse.parse_qsl(raw, keep_blank_values=True):
            safe = readable.fullmatch(key) and re.fullmatch(r"[\w.-]{0,80}", val)
            visible.append((key, val if safe else "…"))
        return urllib.parse.urlencode(visible)

    address = base + ("?" + query(parts.query) if parts.query else "")
    if parts.fragment:
        route, _, params = parts.fragment.partition("?")
        if route.startswith("/") or route.startswith("!/"):
            address += "#" + route + ("?" + query(params) if params else "")
        elif re.fullmatch(r"(?:chapter|section|tab)[-_/]?[\w-]{1,30}", route, re.I):
            address += "#" + route
        else:
            address += "#…"
    return address.replace("%E2%80%A6", "…")


def private_json(path, value):
    """以 0600 临时文件原子发布，只在已核对的 local 目录内调用。"""
    temporary = path.with_name(path.name + ".tmp-" + str(os.getpid()))
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def webkit_config_path(product, *, root=ROOT):
    """定位独立 WebKit 配置，避免复用 Chrome 的会话文件和端口。"""
    if not isinstance(product, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", product):
        raise ServiceError("WEBKIT_PRODUCT_INVALID")
    return Path(root) / "local/webkit" / product / "browser.json"


def configure_webkit(product, *, environment=None, port=None, root=ROOT):
    """根据产品环境创建独立 WebKit 配置。此命令只准备本机目录，不访问业务页面。"""
    root = Path(root).resolve()
    config = webkit_config_path(product, root=root)
    local = root / "local"
    private_paths = (local, config, config.parent, config.parent.parent)
    if any(path.is_symlink() for path in private_paths):
        raise ServiceError("WEBKIT_CONFIG_SYMLINK")
    project = root / "execution-runtime/projects" / product / "project.json"
    if not project.is_file():
        raise ServiceError("WEBKIT_PRODUCT_NOT_FOUND")
    origins = json.loads(project.read_text(encoding="utf-8")).get("allowed_origins", [])
    config.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (config.parent / ".configure.lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if config.exists():
            if environment is not None or port is not None:
                raise ServiceError("WEBKIT_CONFIG_ALREADY_EXISTS")
            return {"status": "WEBKIT_CONFIGURED", "config": str(config), "reused": True}
        if environment is None:
            if len(origins) != 1:
                raise ServiceError("WEBKIT_ENVIRONMENT_REQUIRED")
            environment = origins[0]
        parsed = urllib.parse.urlsplit(environment)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ServiceError("WEBKIT_ENVIRONMENT_INVALID")
        _ = parsed.port
        if port is None:
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
        if not 1024 <= port <= 65535:
            raise ServiceError("WEBKIT_PORT_INVALID")
        private_json(
            config,
            {
                "browser_engine": "webkit",
                "environment": environment,
                "port": port,
                "playwright_module": str(root / "node_modules/playwright-core/index.mjs"),
                "session_file": str(config.parent / "browser-session.json"),
                "pin_file": str(config.parent / "execution-tab.json"),
                "output_root": str(config.parent / "evidence"),
            },
        )
    return {"status": "WEBKIT_CONFIGURED", "config": str(config), "reused": False}


def configure_managed(product, config, *, root=ROOT):
    """从共享产品规则生成本机私有策略；只写 local，不建立浏览器或网络连接。"""
    root = Path(root).resolve()
    if not isinstance(product, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", product):
        raise ServiceError("MANAGED_ORIGIN_PRODUCT_INVALID")
    local = root / "local"
    config = Path(config).expanduser()
    config = config if config.is_absolute() else root / config
    if local.is_symlink() or not config.resolve().is_relative_to(local.resolve()):
        raise ServiceError("MANAGED_ORIGIN_CONFIG_OUTSIDE_LOCAL")
    if any(path.is_symlink() for path in (config, *config.parents) if path != root.parent):
        raise ServiceError("MANAGED_ORIGIN_CONFIG_SYMLINK")
    config = config.resolve()
    source = root / "execution-runtime/projects" / product / "project.json"
    if (not source.is_file() or source.is_symlink()
            or not source.resolve().is_relative_to(root / "execution-runtime/projects")):
        raise ServiceError("MANAGED_ORIGIN_PRODUCT_POLICY_MISSING")
    shared = json.loads(source.read_text(encoding="utf-8"))
    policy = shared.get("managed_origin_policy")
    if shared.get("id") != product or not isinstance(policy, dict):
        raise ServiceError("MANAGED_ORIGIN_PRODUCT_POLICY_MISSING")
    rules = policy.get("rules")
    if policy.get("version") != 1 or not isinstance(rules, list) or not 1 <= len(rules) <= 16:
        raise ServiceError("MANAGED_ORIGIN_PRODUCT_POLICY_INVALID")
    for rule in rules:
        if not isinstance(rule, dict) or set(rule) - {
            "origin", "path_prefix", "platform", "ignored_empty_query_keys",
            "view_state_checkbox_rules",
        }:
            raise ServiceError("MANAGED_ORIGIN_PRODUCT_POLICY_INVALID")
        if not isinstance(rule.get("origin"), str):
            raise ServiceError("MANAGED_ORIGIN_PRODUCT_POLICY_INVALID")
        origin = urllib.parse.urlsplit(rule["origin"])
        if (origin.scheme != "https" or not origin.netloc or origin.username or origin.password
                or rule["origin"] != f"https://{origin.netloc}"
                or rule["origin"] not in shared.get("allowed_origins", [])
                or not isinstance(rule.get("platform"), str) or not 1 <= len(rule["platform"]) <= 64
                or not isinstance(rule.get("path_prefix"), str)
                or not re.fullmatch(r"/(?:[A-Za-z0-9_-]+/)+", rule["path_prefix"])):
            raise ServiceError("MANAGED_ORIGIN_PRODUCT_POLICY_INVALID")
        keys = rule.get("ignored_empty_query_keys", [])
        views = rule.get("view_state_checkbox_rules", [])
        if (not isinstance(keys, list) or len(keys) > 16
                or any(not isinstance(key, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", key)
                       for key in keys)
                or not isinstance(views, list) or len(views) > 8):
            raise ServiceError("MANAGED_ORIGIN_PRODUCT_POLICY_INVALID")
        for view in views:
            if (not isinstance(view, dict) or set(view) != {"label_selector", "exact_label"}
                    or not isinstance(view["label_selector"], str)
                    or not re.fullmatch(r"label(?:\.[A-Za-z][A-Za-z0-9_-]*)+", view["label_selector"])
                    or not isinstance(view["exact_label"], str) or not 1 <= len(view["exact_label"]) <= 80
                    or view["exact_label"] != " ".join(view["exact_label"].split())):
                raise ServiceError("MANAGED_ORIGIN_PRODUCT_POLICY_INVALID")
    settings = json.loads(config.read_text(encoding="utf-8"))
    browser = settings.get("browser", settings) if isinstance(settings, dict) else None
    if not isinstance(browser, dict):
        raise ServiceError("INVALID_BROWSER_CONFIGURATION")
    destination = config.parent / "managed-origin-policy.json"
    if destination.is_symlink():
        raise ServiceError("MANAGED_ORIGIN_CONFIG_SYMLINK")
    browser["managed_origin_policy_file"] = str(destination.relative_to(root))
    private_json(destination, {"version": 1, "products": {product: rules}})
    private_json(config, settings)
    return {"status": "MANAGED_ORIGIN_CONFIGURED", "product_id": product,
            "rule_count": len(rules), "policy_file": str(destination.relative_to(root)),
            "config": str(config.relative_to(root)), "browser_connections": 0,
            "worker_restart_required": True}


def configure_preview(product, config, release, *, root=ROOT):
    """从已校验冻结包生成local策略快照；配置和启动均不要求手工export。"""
    root = Path(root).resolve()
    if not isinstance(product, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", product):
        raise ServiceError("NAMED_PREVIEW_PRODUCT_INVALID")
    local = root / "local"
    config = Path(config).expanduser()
    config = config if config.is_absolute() else root / config
    if local.is_symlink() or not config.resolve().is_relative_to(local.resolve()):
        raise ServiceError("NAMED_PREVIEW_CONFIG_OUTSIDE_LOCAL")
    if any(p.is_symlink() for p in (config, *config.parents) if p != root.parent):
        raise ServiceError("NAMED_PREVIEW_CONFIG_SYMLINK")
    sys.path.insert(0, str(root / "execution-runtime"))
    from runner_core.action_plans import verify_release

    release = Path(release).resolve()
    try:
        manifest = verify_release(release)
        if manifest.get("project_id", product) != product:
            raise ValueError("product")
        relative = "projects/" + product + "/project.json"
        source = release / relative
        if relative not in manifest["files"] or source.is_symlink():
            raise ValueError("untracked policy")
        shared = json.loads(source.read_text())
        policy = shared["named_preview_policy"]
        if shared["id"] != product or policy["product_id"] != product or policy["version"] != 1:
            raise ValueError("policy")
    except Exception as error:
        raise ServiceError("NAMED_PREVIEW_FROZEN_POLICY_INVALID") from error
    settings = json.loads(config.read_text())
    browser = settings.get("browser", settings) if isinstance(settings, dict) else None
    if not isinstance(browser, dict):
        raise ServiceError("INVALID_BROWSER_CONFIGURATION")
    destination = config.parent / "named-preview-project.json"
    if destination.is_symlink():
        raise ServiceError("NAMED_PREVIEW_CONFIG_SYMLINK")
    private_json(destination, {"id": product, "named_preview_policy": policy})
    browser["named_preview_project_file"] = str(destination.relative_to(root))
    browser["named_preview_project_sha256"] = hashlib.sha256(destination.read_bytes()).hexdigest()
    private_json(config, settings)
    return {"status": "NAMED_PREVIEW_CONFIGURED", "product_id": product,
            "worker_restart_required": True, "browser_connections": 0}


class BrowserService:
    """持久 worker 管理器；进程与传输可注入，方便离线核对所有权和重复启动。"""

    def __init__(
        self,
        config,
        *,
        root=ROOT,
        popen=subprocess.Popen,
        identity=process_identity,
        rpc=None,
        kill=os.kill,
        port_free=None,
        sleep=time.sleep,
    ):
        self.root = Path(root).resolve()
        self.local = self.root / "local"
        if self.local.is_symlink():
            raise ServiceError("LOCAL_DIRECTORY_SYMLINK_NOT_ALLOWED")
        self.config_path = Path(config).expanduser().resolve()
        self.popen, self.identity, self.kill, self.sleep = popen, identity, kill, sleep
        self.rpc_override = rpc
        self.port_free = port_free or self._port_free
        self.config = self._read_config()
        self.worker = self.root / "execution-runtime/browser-worker.mjs"
        self.session_file = self._local_path("session_file")
        self.pin_file = self._local_path("pin_file")
        self.output_root = self._local_path("output_root")
        self.owner_file = self.session_file.with_suffix(".owner.json")
        self.log_file = self.session_file.with_suffix(".log")
        self.identity_file = self.session_file.with_suffix(".identity.json")
        self.lock_file = self.session_file.with_suffix(".lock")

    def _read_config(self):
        try:
            value = json.loads(self.config_path.read_text(encoding="utf-8"))
            browser = value.get("browser", value)
            if not isinstance(browser, dict):
                raise ValueError("invalid browser section")
            port = browser.get("port")
            if type(port) is not int or not 0 < port < 65536:
                raise ValueError("invalid port")
            engine = browser.get("browser_engine", "chrome")
            if engine not in ("chrome", "webkit"):
                raise ValueError("invalid browser engine")
            if engine == "webkit" and browser.get("cdp") is not None:
                raise ValueError("WebKit does not use CDP")
            for name in (("cdp", "environment") if engine == "chrome" else ("environment",)):
                raw = browser[name]
                parsed = urllib.parse.urlsplit(raw)
                schemes = {"http", "https", "ws", "wss"} if name == "cdp" else {"http", "https"}
                if (
                    parsed.scheme not in schemes
                    or not parsed.hostname
                    or parsed.username
                    or parsed.password
                ):
                    raise ValueError("invalid address")
                if name == "environment" and (parsed.query or parsed.fragment):
                    raise ValueError("invalid environment")
            module = Path(browser["playwright_module"]).expanduser()
            if not module.is_absolute():
                raise ValueError("invalid Playwright module")
            node = browser.get("node") or shutil.which("node")
            if not node or not Path(node).is_absolute():
                raise ValueError("invalid node executable")
            environment = urllib.parse.urlsplit(browser["environment"])
            host = environment.hostname.encode("idna").decode().lower()
            if ":" in host:
                host = "[" + host + "]"
            port = environment.port
            if port and not (
                (environment.scheme == "https" and port == 443)
                or (environment.scheme == "http" and port == 80)
            ):
                host += ":" + str(port)
            normal_environment = urllib.parse.urlunsplit(
                (environment.scheme, host, environment.path or "/", "", "")
            )
            return {
                **browser,
                "browser_engine": engine,
                "cdp": browser.get("cdp"),
                "environment": normal_environment,
                "node": str(Path(node).resolve()),
                "playwright_module": str(module.resolve()),
            }
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            raise ServiceError("INVALID_BROWSER_CONFIGURATION") from None

    def _local_path(self, key):
        try:
            raw = Path(self.config[key]).expanduser()
            path = (raw if raw.is_absolute() else self.root / raw).resolve()
            if not path.is_relative_to(self.local.resolve()) or path == self.local.resolve():
                raise ValueError("outside local")
            return path
        except (KeyError, TypeError, ValueError):
            raise ServiceError("RUNTIME_PATH_OUTSIDE_LOCAL") from None

    def _private_read(self, path):
        try:
            metadata = path.lstat()
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid():
                raise ServiceError("PRIVATE_FILE_OWNER_OR_TYPE_MISMATCH")
            if metadata.st_mode & 0o077 or metadata.st_size > 65536:
                raise ServiceError("PRIVATE_FILE_PERMISSIONS_INVALID")
            value = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                raise ValueError("not an object")
            return value
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            raise ServiceError("INVALID_PRIVATE_STATE") from None

    def _session(self):
        value = self._private_read(self.session_file)
        if value is None:
            return None
        if (
            type(value.get("pid")) is not int
            or value["pid"] <= 0
            or type(value.get("port")) is not int
            or value["port"] != self.config["port"]
            or not isinstance(value.get("token"), str)
            or not re.fullmatch(r"[0-9a-f]{48}", value["token"])
        ):
            raise ServiceError("INVALID_WORKER_SESSION")
        if (
            value.get("endpoint") != self.config["cdp"]
            or value.get("browser_engine", "chrome") != self.config["browser_engine"]
            or value.get("script") != str(self.worker)
        ):
            raise ServiceError("SESSION_CONFIG_MISMATCH")
        process = self.identity(value["pid"])
        if (
            not process
            or process.get("uid") != os.getuid()
            or str(self.worker) not in process.get("command", "")
        ):
            raise ServiceError("STALE_OR_FOREIGN_SESSION")
        return value

    @staticmethod
    def _rpc_value(raw, http_status, operation):
        if len(raw) > 1048576:
            raise ServiceError("WORKER_RPC_RESPONSE_TOO_LARGE")
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise ServiceError("WORKER_RPC_INVALID_RESPONSE") from None
        if not isinstance(value, dict):
            raise ServiceError("WORKER_RPC_INVALID_RESPONSE")
        if http_status >= 400 or value.get("error"):
            # 只回传已知业务代号。其他错误文字可能带 URL、输入或凭据，统一脱敏。
            allowed = r"original_execution_marker_not_unique:\d+|execution_(?:pin_conflict|pin_in_progress|tab_closed_or_not_pinned|tab_closed_no_auto_rebind)|pinned_tab_url_mismatch|pin_url_outside_environment|pin_target_changed|saved_execution_target_conflict|invalid_expected_target_id|session_disconnected|target_identity_unavailable|unknown_operation|open_tab_(?:invalid_url|url_outside_environment|in_progress|existing_target_not_unique|delivery_unknown)"
            allowed += r"|workbench_tab_(?:unavailable|result_unknown)"
            allowed += r"|WEBKIT_OPERATION_UNSUPPORTED"
            raw_reason = value.get("reason")
            reason = (
                raw_reason
                if isinstance(raw_reason, str) and re.fullmatch(allowed, raw_reason)
                else "HTTP_" + str(http_status) + "_OPERATION_ERROR"
            )
            raise WorkerOperationRejected(operation, http_status, reason)
        return value

    def _rpc(self, session, operation, args=None):
        if self.rpc_override:
            return self.rpc_override(session, operation, args or {})
        request = urllib.request.Request(
            "http://127.0.0.1:" + str(session["port"]) + "/",
            data=json.dumps({"op": operation, "args": args or {}}).encode(),
            headers={"Content-Type": "application/json", "x-runner-token": session["token"]},
        )
        try:
            # 本机控制通道不经过环境 HTTP 代理，避免认证头进入外部转发器。
            timeout = (
                10 if operation == "open_tab" and self.config["browser_engine"] == "webkit" else 2
            )
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                request, timeout=timeout
            ) as response:
                return self._rpc_value(response.read(1048577), response.status, operation)
        except urllib.error.HTTPError as error:
            # HTTP 500 + 原始业务 reason 也证明请求已到达 worker，不当作网络断线重连。
            with error:
                return self._rpc_value(error.read(1048577), error.code, operation)
        except TimeoutError:
            raise ServiceError("WORKER_RPC_TIMEOUT") from None
        except urllib.error.URLError as error:
            code = (
                "WORKER_RPC_TIMEOUT"
                if isinstance(error.reason, TimeoutError)
                else "WORKER_RPC_UNAVAILABLE"
            )
            raise ServiceError(code) from None
        except OSError:
            raise ServiceError("WORKER_RPC_UNAVAILABLE") from None

    def _owner(self):
        return self._private_read(self.owner_file)

    def _owned_process(self, owner):
        if (
            not owner
            or owner.get("script") != str(self.worker)
            or owner.get("kind") != "runner-browser-service-v1"
        ):
            return False
        saved = owner.get("process")
        if (
            not isinstance(saved, dict)
            or saved.get("uid") != os.getuid()
            or saved.get("command") != self.config["node"] + " " + str(self.worker)
        ):
            return False
        if type(saved.get("pid")) is not int or saved["pid"] <= 0:
            return False
        return self.identity(saved.get("pid")) == saved

    @staticmethod
    def _redact(value, secret):
        """页面标题等非可信文字也不能把会话 token 带到公共诊断中。"""
        if isinstance(value, str):
            return value.replace(secret, "[REDACTED]")
        if isinstance(value, list):
            return [BrowserService._redact(item, secret) for item in value]
        if isinstance(value, dict):
            return {key: BrowserService._redact(item, secret) for key, item in value.items()}
        return value

    def status(self, *, include_slots=False, tab_addresses=False):
        """只读查询现有服务；连接中明确等待授权，不生成新连接。"""
        try:
            session = self._session()
            if session is None:
                owner = self._owner()
                if owner and owner.get("state") != "stopped":
                    return {
                        "status": "STARTING" if self._owned_process(owner) else "STALE_OWNER",
                        "can_start": False,
                    }
                return {"status": "NEEDS_START", "can_start": True}
            state = self._rpc(session, "status")
            if (
                not isinstance(state, dict)
                or not isinstance(state.get("pages", []), list)
                or (
                    state.get("execution_pin") is not None
                    and not isinstance(state["execution_pin"], dict)
                )
            ):
                raise ServiceError("INVALID_WORKER_STATUS")
            worker_state = state.get("status")
            capabilities = state.get("capabilities", [])
            if not isinstance(capabilities, list) or any(
                not isinstance(item, str) for item in capabilities
            ):
                raise ServiceError("INVALID_WORKER_STATUS")
            if (
                worker_state != "connecting"
                and state.get("environment") != self.config["environment"]
            ):
                return {"status": "SESSION_CONFIG_MISMATCH", "can_start": False}
            names = {
                "connecting": (
                    "STARTING" if self.config["browser_engine"] == "webkit"
                    else "WAITING_FOR_BROWSER_APPROVAL"
                ),
                "disconnected": "DISCONNECTED",
                "failed": "WORKER_FAILED",
            }
            name = names.get(worker_state)
            pin = state.get("execution_pin")
            if worker_state == "connected":
                name = (
                    "RUNNING"
                    if state.get("task_pool_configured")
                    else "BLOCKED_TARGET_CLOSED"
                    if pin and pin.get("closed")
                    else "RUNNING"
                    if pin
                    else "NEEDS_PIN"
                )
            if name is None:
                raise ServiceError("INVALID_WORKER_STATUS")
            anchor = (state.get("execution_anchor") or {}).get("target_id")
            child_ids = {
                item.get("target_id") for item in state.get("owned_page_family", [])
                if isinstance(item, dict) and item.get("target_id") != anchor
            }
            pages = [
                {
                    "target_id": page.get("target_id"),
                    "page_id": page.get("page_id"),
                    "url": public_url(page.get("url")),
                    "title": page.get("title"),
                    "eligible": page.get("eligible", False),
                    "pinned": page.get("pinned", False),
                    "target_error": page.get("target_error"),
                }
                for page in state.get("pages", [])
                if isinstance(page, dict)
            ]
            if tab_addresses:
                for page, row in zip((p for p in state.get("pages", []) if isinstance(p, dict)), pages):
                    identity = [session["pid"], page.get("page_id"), row["target_id"], page.get("url")]
                    row.update(
                        url=tab_address(page.get("url")),
                        controlled_child=row["target_id"] in child_ids,
                        selection=hashlib.sha256(json.dumps(identity).encode()).hexdigest(),
                    )
            result = {
                "status": name,
                "can_start": False,
                "pid": session["pid"],
                "environment": public_url(self.config["environment"]),
                "execution_pin": self._public_pin(pin),
                "task_pool_configured": state.get("task_pool_configured", False),
                "connected_at": state.get("connectedAt"),
                "capabilities": capabilities,
                "background_handoff_ready": {"background_page_handoff", "owned_page_cleanup"}
                <= set(capabilities),
                "pages": pages,
                "owned": self._owned_process(self._owner()),
            }
            if tab_addresses:
                result["required_target_id"] = state.get("required_target_id")
            if include_slots and result["task_pool_configured"]:
                try:
                    result["pool_status"] = self._rpc(session, "pool_status")
                except ServiceError:
                    result["pool_status"] = {}
            if isinstance(state.get("network_evidence"), dict):
                result["network_evidence"] = state["network_evidence"]
            if self.config["browser_engine"] == "webkit":
                result["browser_engine"] = "webkit"
                result["download_policy"] = state.get("downloadPolicy")
                if state.get("lastError") in {
                    "WEBKIT_NOT_INSTALLED", "WEBKIT_EXPORT_REQUIRED", "WEBKIT_LAUNCH_FAILED",
                    "WEBKIT_POLICY_UNSUPPORTED", "WEBKIT_DISCONNECTED",
                }:
                    result["reason"] = state["lastError"]
            return self._redact(result, session["token"])
        except ServiceError as error:
            return {**error.public(), "can_start": False}

    @staticmethod
    def _public_pin(pin):
        if not isinstance(pin, dict):
            return None
        return {
            key: public_url(pin[key]) if key.endswith("url") else pin.get(key)
            for key in ("page_id", "target_id", "url", "initial_url", "closed", "bound_by")
            if key in pin
        }

    def _ensure_directories(self):
        for path in (self.session_file.parent, self.pin_file.parent, self.output_root):
            for directory in [
                self.local,
                *reversed(list(path.relative_to(self.local).parents)),
                path,
            ]:
                actual = directory if directory.is_absolute() else self.local / directory
                actual.mkdir(parents=True, exist_ok=True, mode=0o700)
                if actual.stat().st_uid != os.getuid():
                    raise ServiceError("LOCAL_DIRECTORY_OWNER_MISMATCH")
                actual.chmod(0o700)

    @contextlib.contextmanager
    def _locked(self):
        self._ensure_directories()
        descriptor = os.open(
            self.lock_file, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600
        )
        try:
            os.fchmod(descriptor, 0o600)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ServiceError("BROWSER_SERVICE_BUSY") from None
            yield
        finally:
            os.close(descriptor)

    @staticmethod
    def _port_free(port):
        probe = socket.socket()
        try:
            # 与Node监听器一致地允许已退出连接的TIME_WAIT；活跃监听仍拒绝绑定。
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False
        finally:
            probe.close()

    def start(self):
        """仅在确无会话、无在途 owned worker 且端口空闲时，创建一次持久进程。"""
        with self._locked():
            existing = self.status()
            if not existing.get("can_start"):
                return {
                    **existing,
                    "reused": existing["status"]
                    in {"RUNNING", "NEEDS_PIN", "WAITING_FOR_BROWSER_APPROVAL"},
                    "spawned": False,
                }
            if not self.port_free(self.config["port"]):
                return {"status": "PORT_OCCUPIED", "spawned": False}
            if not self.worker.is_file():
                raise ServiceError("BROWSER_WORKER_MISSING")
            if not Path(self.config["playwright_module"]).is_file() or not os.access(
                self.config["node"], os.X_OK
            ):
                raise ServiceError("BROWSER_PREREQUISITES_MISSING")
            env = {
                key: value
                for key, value in os.environ.items()
                if key in {"PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "SYSTEMROOT"}
            }
            env.update(
                {
                    "RUNNER_PLAYWRIGHT_MODULE": self.config["playwright_module"],
                    "RUNNER_ENVIRONMENT": self.config["environment"],
                    "RUNNER_PORT": str(self.config["port"]),
                    "RUNNER_SESSION_FILE": str(self.session_file),
                    "RUNNER_PIN_FILE": str(self.pin_file),
                    "RUNNER_OUTPUT_ROOT": str(self.output_root),
                    "RUNNER_CONNECT_TIMEOUT_MS": "0",
                }
            )
            if self.config["browser_engine"] == "webkit":
                env.update(
                    {
                        "RUNNER_BROWSER_ENGINE": "webkit",
                        "RUNNER_WEBKIT_PROFILE": str(self.session_file.parent / "profile"),
                        "RUNNER_WEBKIT_DOWNLOADS": str(self.session_file.parent / "downloads"),
                    }
                )
            else:
                env["RUNNER_CDP"] = self.config["cdp"]
            if self.config.get("managed_origin_policy_file"):
                policy = Path(self.config["managed_origin_policy_file"]).expanduser()
                policy = (policy if policy.is_absolute() else self.root / policy).resolve()
                if not policy.is_relative_to(self.local.resolve()) or not policy.is_file():
                    raise ServiceError("MANAGED_ORIGIN_POLICY_OUTSIDE_LOCAL")
                env["RUNNER_MANAGED_ORIGIN_POLICY"] = str(policy)
            if self.config.get("network_evidence_policy_file"):
                policy = self._local_path("network_evidence_policy_file")
                if self._private_read(policy) is None:
                    raise ServiceError("NETWORK_EVIDENCE_POLICY_MISSING")
                env["RUNNER_NETWORK_EVIDENCE_POLICY"] = str(policy)
            if self.config.get("named_preview_project_file"):
                project = Path(self.config["named_preview_project_file"]).expanduser()
                project = (project if project.is_absolute() else self.root / project).resolve()
                if not project.is_relative_to(self.local.resolve()) or not project.is_file():
                    raise ServiceError("NAMED_PREVIEW_PROJECT_OUTSIDE_LOCAL")
                expected = self.config.get("named_preview_project_sha256")
                if hashlib.sha256(project.read_bytes()).hexdigest() != expected:
                    raise ServiceError("NAMED_PREVIEW_PROJECT_HASH_MISMATCH")
                env["RUNNER_NAMED_PREVIEW_PROJECT_FILE"] = str(project)
                env["RUNNER_NAMED_PREVIEW_PROJECT_SHA256"] = expected
            if self.config.get("feedback_url"):
                env["RUNNER_FEEDBACK_URL"] = self.config["feedback_url"]
            descriptor = os.open(
                self.log_file,
                os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "ab", buffering=0) as output:
                process = self.popen(
                    [self.config["node"], str(self.worker)],
                    cwd=self.root,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            identity = None
            for _ in range(20):
                identity = self.identity(process.pid)
                if identity:
                    break
                if process.poll() is not None:
                    return {"status": "WORKER_START_FAILED", "spawned": True}
                self.sleep(0.025)
            if (
                not identity
                or identity.get("uid") != os.getuid()
                or identity.get("command") != self.config["node"] + " " + str(self.worker)
            ):
                return {"status": "WORKER_IDENTITY_UNCONFIRMED", "spawned": True}
            private_json(
                self.owner_file,
                {
                    "kind": "runner-browser-service-v1",
                    "state": "started",
                    "script": str(self.worker),
                    "process": identity,
                    "endpoint": self.config["cdp"],
                    "environment": self.config["environment"],
                },
            )
            for _ in range(40):
                state = self.status()
                if state["status"] not in {"STARTING", "NEEDS_START"}:
                    return {**state, "spawned": True, "reused": False}
                if process.poll() is not None:
                    return {"status": "WORKER_START_FAILED", "spawned": True}
                self.sleep(0.025)
            return {"status": "STARTING", "spawned": True, "reused": False}

    def pin(self, *, target_id=None, url=None):
        """通过既有连接明确绑定标签；只读回显身份，绝不自动创建或激活页面。"""
        if bool(target_id) == bool(url):
            raise ServiceError("EXACTLY_ONE_PIN_SELECTOR_REQUIRED")
        with self._locked():
            current = self.status()
            if current["status"] not in {"RUNNING", "NEEDS_PIN"}:
                return current
            session = self._session()
            self._rpc(
                session,
                "pin",
                {"expectedTargetId": target_id} if target_id else {"expectedUrl": url},
            )
            result = self.status()
            if result["status"] == "RUNNING":
                pin = result["execution_pin"]
                row = next(
                    (
                        page
                        for page in result["pages"]
                        if page.get("target_id") == pin.get("target_id")
                    ),
                    {},
                )
                business_identity = {
                    **pin,
                    "title": row.get("title"),
                    "environment": result["environment"],
                }
                private_json(self.identity_file, business_identity)
                result["business_identity"] = business_identity
            return result

    def open(self, *, url, exclude=None):
        """仅显式 open 命令后台开页；不作为 start/status/pin 的自动恢复动作。"""
        if not isinstance(url, str) or not url.strip():
            raise ServiceError("OPEN_TAB_URL_REQUIRED")
        with self._locked():
            current = self.status()
            allowed = {"RUNNING", "NEEDS_PIN"}
            if exclude is not None:
                allowed.add("BLOCKED_TARGET_CLOSED")
            if current["status"] not in allowed:
                return current
            session = self._session()
            receipt = self._rpc(session, "open_tab", {"url": url, **({"exclude": exclude} if exclude else {})})
            if (
                not isinstance(receipt, dict)
                or not isinstance(receipt.get("target_id"), str)
                or not receipt["target_id"]
                or type(receipt.get("created")) is not bool
                or type(receipt.get("reused")) is not bool
                or receipt["created"] == receipt["reused"]
            ):
                raise ServiceError("OPEN_TAB_RECEIPT_INVALID_CHECK_TARGETS")
            result = {
                "status": "TAB_OPENED" if receipt["created"] else "TAB_REUSED",
                "created": receipt["created"],
                "reused": receipt["reused"],
                "target_id": receipt["target_id"],
                "url": public_url(receipt.get("url")),
                "background": receipt.get("background") is True if receipt["created"] else None,
                "bound_automatically": False,
            }
            private_json(self.session_file.with_suffix(".open.json"), result)
            return self._redact(result, session["token"])

    def switch_workbench_tab(self, target_id, *, worker_pid):
        """在已核对的同一 worker 中处理工作台的一次人工切换。"""
        session = self._session()
        if session is None or session["pid"] != worker_pid:
            raise ServiceError("WORKBENCH_TAB_CONNECTION_CHANGED")
        receipt = self._rpc(session, "switch_workbench_tab", {"target_id": target_id})
        if receipt.get("target_id") != target_id or receipt.get("switched") is not True:
            raise ServiceError("WORKBENCH_TAB_RECEIPT_INVALID")
        return receipt

    def network_evidence(self, action):
        """通过既有 worker 控制显式启用的网络证据，不建立新连接。"""
        operations = {
            "network-start": "network_evidence_start",
            "network-stop": "network_evidence_stop",
            "network-status": "network_evidence_status",
        }
        current = self.status()
        if "passive_network_evidence_v1" not in current.get("capabilities", []):
            return {"status": "NETWORK_EVIDENCE_UNAVAILABLE", "worker_status": current["status"]}
        session = self._session()
        result = self._rpc(session, operations[action])
        if result.get("state") not in {"stopped", "changing", "recording", "no_active_targets"}:
            raise ServiceError("INVALID_NETWORK_EVIDENCE_STATUS")
        return self._redact(
            {"status": "NETWORK_EVIDENCE_" + result["state"].upper(), "network_evidence": result},
            session["token"],
        )

    def _process_exists(self, pid):
        """ps 无结果时再次用信号 0 只读确认；权限错误不当作进程已经退出。"""
        try:
            self.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except (PermissionError, OSError):
            return True

    def stop(self, *, disconnected_only=False):
        """只停止本工具记录且进程指纹未改变的 worker，保留 pin 供下次原标签恢复。"""
        with self._locked():
            if disconnected_only and self.status()["status"] not in {"DISCONNECTED", "WORKER_FAILED"}:
                return {"status": "CONNECTION_CHANGED", "stopped": False}
            if disconnected_only or self.config["browser_engine"] == "webkit":
                pool = self._private_read(Path(str(self.pin_file) + ".pool.json"))
                if pool and pool.get("leases"):
                    return {"status": "TASK_LEASE_HELD", "stopped": False}
            owner = self._owner()
            if not owner:
                return {"status": "NOT_OWNED_NO_STOP", "stopped": False}
            if owner.get("state") == "stopped":
                return {"status": "ALREADY_STOPPED", "stopped": False}
            if not self._owned_process(owner):
                return {"status": "OWNERSHIP_MISMATCH_NO_STOP", "stopped": False}
            session = self._session()
            if (
                (session is not None and session["pid"] != owner["process"]["pid"])
                or owner.get("endpoint") != self.config["cdp"]
                or owner.get("environment") != self.config["environment"]
            ):
                return {"status": "SESSION_OWNERSHIP_MISMATCH_NO_STOP", "stopped": False}
            # 发信号前再次核对，缩短 PID 退出/复用造成的竞态窗口。
            if not self._owned_process(owner):
                return {"status": "OWNERSHIP_MISMATCH_NO_STOP", "stopped": False}
            pid = owner["process"]["pid"]
            self.kill(pid, signal.SIGTERM)
            for _ in range(100):
                current = self.identity(pid)
                fingerprint_changed = current is not None and current != owner["process"]
                process_gone = current is None and not self._process_exists(pid)
                if fingerprint_changed or process_gone:
                    latest = self._private_read(self.session_file)
                    if latest and (
                        latest.get("pid") != pid
                        or session
                        and latest.get("token") != session.get("token")
                    ):
                        return {
                            "status": "STOPPED_FOREIGN_SESSION_PRESERVED",
                            "stopped": True,
                            "chrome_closed": False,
                        }
                    self.session_file.unlink(missing_ok=True)
                    if self.config["browser_engine"] == "webkit":
                        # 浏览器随本 worker 退出。旧页面身份只供追溯，下次仍须显式绑定。
                        for old in (self.pin_file, Path(str(self.pin_file) + ".pool.json")):
                            if old.exists():
                                old.rename(old.with_name(f"{old.name}.{time.time_ns()}.closed"))
                    private_json(self.owner_file, {**owner, "state": "stopped"})
                    return {"status": "STOPPED", "stopped": True, "chrome_closed": False}
                self.sleep(0.025)
            return {"status": "STOP_PENDING", "stopped": False, "chrome_closed": False}


def main(argv=None):
    """统一 CLI 只输出脱敏 JSON；错误原因使用固定代号，不打印 traceback 或 token。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=(
        "start", "status", "pin", "open", "stop", "configure-managed", "configure-preview",
        "network-start", "network-stop", "network-status", "configure-webkit",
    ))
    configs = parser.add_mutually_exclusive_group()
    configs.add_argument("--config", type=Path)
    configs.add_argument("--browser", choices=("webkit",))
    parser.add_argument("--product")
    parser.add_argument("--environment", help="configure-webkit 使用的产品根地址")
    parser.add_argument("--port", type=int, help="configure-webkit 可选的本机 worker 端口")
    parser.add_argument("--release", type=Path)
    selectors = parser.add_mutually_exclusive_group()
    selectors.add_argument("--target-id")
    selectors.add_argument("--url")
    args = parser.parse_args(argv)
    try:
        if args.action == "configure-webkit":
            if args.config:
                raise ServiceError("WEBKIT_USES_PRODUCT_CONFIG")
            result = configure_webkit(
                args.product or "example", environment=args.environment, port=args.port
            )
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.environment is not None or args.port is not None:
            raise ServiceError("WEBKIT_OPTIONS_REQUIRE_CONFIGURE")
        if args.browser == "webkit":
            args.config = webkit_config_path(args.product or "example")
            if not args.config.is_file():
                raise ServiceError("WEBKIT_CONFIG_REQUIRED")
            if args.action in ("configure-managed", "configure-preview") or args.action.startswith(
                "network-"
            ):
                raise ServiceError("WEBKIT_OPERATION_UNSUPPORTED")
        args.config = args.config or ROOT / "local/runner.local.json"
        if args.action == "configure-preview":
            if args.release is None:
                raise ServiceError("NAMED_PREVIEW_RELEASE_REQUIRED")
            result = configure_preview(args.product, args.config, args.release)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.action == "configure-managed":
            result = configure_managed(args.product, args.config)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        service = BrowserService(args.config)
        if args.action == "pin":
            result = service.pin(target_id=args.target_id, url=args.url)
        elif args.action == "open":
            result = service.open(url=args.url)
        elif args.action.startswith("network-"):
            result = service.network_evidence(args.action)
        else:
            result = getattr(service, args.action)()
    except ServiceError as error:
        result = error.public()
    except (OSError, ValueError, TypeError):
        result = {"status": "BROWSER_SERVICE_LOCAL_ERROR"}
    print(json.dumps(result, ensure_ascii=False))
    return (
        0
        if result.get("status")
        in {
            "RUNNING",
            "TAB_OPENED",
            "TAB_REUSED",
            "NEEDS_PIN",
            "WAITING_FOR_BROWSER_APPROVAL",
            "STARTING",
            "NEEDS_START",
            "STOPPED",
            "ALREADY_STOPPED",
            "NETWORK_EVIDENCE_STOPPED",
            "NETWORK_EVIDENCE_RECORDING",
            "NETWORK_EVIDENCE_CHANGING",
            "NETWORK_EVIDENCE_NO_ACTIVE_TARGETS",
        }
        else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
