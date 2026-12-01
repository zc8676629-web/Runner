"""为工作台提供批次派发、计划预览，以及查看和切换已绑定标签。"""

import fcntl
import hashlib
import socket
import subprocess
import sys
import threading
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from browser_service import BrowserService, ServiceError, WorkerOperationRejected, private_json, tab_address
from dashboard_data import reconciled_steps, task_flow
from dashboard_labels import task_title
from queue_status import alive, read_object

from .store import WorkspaceError

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "execution-runtime"))
from runner_core.engine import Blocked  # noqa: E402
from runner_core.projects import load_project  # noqa: E402
from runner_core.queue_integrity import eligibility  # noqa: E402
from runner_core.task_queue import TaskQueue  # noqa: E402


def queue_environment(state):
    """取正式计划的运行环境，旧批次兼容从任务规格读取。"""
    parallel = state.get("parallel") or {}
    return parallel.get("environment") or next(
        (
            t["spec"]["environment"]
            for t in state.get("tasks", {}).values()
            if t.get("spec", {}).get("environment")
        ),
        "",
    )


def environment_profile(product, environment):
    """同一产品的不同站点使用独立的本机会话路径。"""
    key = hashlib.sha256(environment.rstrip("/").encode()).hexdigest()[:16]
    return (
        ROOT / "local" / "workbench" / "products" / product / "environments" / key / "browser.json"
    )


def browser_config(product, path=None, state=None, environment=None):
    """优先复用批次旁与其环境一致的本机配置，然后使用该产品的默认配置。"""
    local = ROOT / "local"
    if path:
        environment = queue_environment(state or {})
    if path and path.is_relative_to(local):
        environment = environment.rstrip("/")
        for directory in (path, path.parent):
            candidate = directory / "browser.json"
            if (
                environment
                and read_object(candidate).get("environment", "").rstrip("/") == environment
            ):
                return candidate
    if environment:
        profile = environment_profile(product, environment)
        if profile.is_file():
            return profile
    bound = local / "workbench" / "products" / product / "browser.json"
    if bound.is_file():
        return bound
    candidate = local / "products" / product / "browser.json"
    if product == "example" and not candidate.exists():
        return local / "runner.local.json"
    return candidate


CONNECTED = {"RUNNING", "NEEDS_PIN", "BLOCKED_TARGET_CLOSED"}
BROWSER_TARGET_MISMATCH = "BROWSER_TARGET_MISMATCH"


def matching_page(page, environment):
    """按完整源和路径段匹配。共用域名的项目仍各自独立。"""
    if not page.get("eligible") or not page.get("target_id") or page.get("target_error"):
        return False
    url = urlsplit(page.get("url") or "")
    env = urlsplit(environment)
    root = env.path.rstrip("/")
    default_ports = {"https": 443, "http": 80}
    origin = (url.scheme, url.hostname, url.port or default_ports.get(url.scheme))
    expected = (env.scheme, env.hostname, env.port or default_ports.get(env.scheme))
    return origin == expected and (not root or url.path == root or url.path.startswith(root + "/"))


def browser_target_environment(product, url, *known):
    """从使用者输入的目标 URL 解析产品站点范围。"""
    if not isinstance(url, str) or not url.strip() or len(url) > 4096:
        raise WorkspaceError("请输入完整的 HTTP 或 HTTPS 目标 URL")
    url = url.strip()
    project = load_project(product)
    try:
        parsed = urlsplit(url)
        if parsed.password is not None or not project.accepts_url(url):
            raise ValueError("unsupported target")
        address = {"eligible": True, "target_id": "url", "url": url}
        for environment in known:
            if environment and matching_page(address, environment):
                return environment
        resolve = getattr(project.adapter, "browser_environment", None)
        clean_url = parsed._replace(query="", fragment="").geturl()
        environment = resolve(clean_url) if resolve else f"{parsed.scheme}://{parsed.netloc}/"
        if not environment:
            raise ValueError("unsupported path")
        return environment
    except ValueError as error:
        raise WorkspaceError("目标 URL 不属于当前产品，请核对网址。", 409) from error


def project_service(product, path, state, environment=None, *, prepare=False):
    """读取目标环境的连接，首次连接只由用户操作创建对应配置。"""
    config = browser_config(product, path, state, environment)
    if not config.is_file():
        raise ServiceError("UNCONFIGURED")
    service = BrowserService(config)
    environment = queue_environment(state) if path else environment
    if environment and environment.rstrip("/") != service.config["environment"].rstrip("/"):
        if environment_profile(product, environment).is_file():
            raise ServiceError("SESSION_CONFIG_MISMATCH")
        if prepare:
            return environment_service(product, environment, service)
        raise ServiceError("NEEDS_START")
    return service


def environment_service(product, environment, base):
    """借用原浏览器调试入口，为目标站点建立独立的本机 worker 配置。"""
    if base.config["environment"].rstrip("/") == environment.rstrip("/"):
        return base
    config = environment_profile(product, environment)
    config.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (config.parent / ".configure.lock").open("a", encoding="utf-8") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        if not config.exists():
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            private_json(
                config,
                {
                    **{
                        key: base.config[key]
                        for key in ("browser_engine", "cdp", "node", "playwright_module")
                    },
                    "environment": environment,
                    "port": port,
                    "session_file": str(config.parent / "session.json"),
                    "pin_file": str(config.parent / "pin.json"),
                    "output_root": str(config.parent / "evidence"),
                },
            )
    return BrowserService(config)


@contextmanager
def idle_batch(path):
    """和命令行调度共用运行锁，防止检查到空闲后另一进程刚好启动。"""
    if path is None:
        yield
        return
    with (path / "runner.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise WorkspaceError("本批调度器正在运行，结束后可以更换标签。", 409) from error
        yield


@lru_cache(maxsize=16)
def _worker_pages(pid):
    # 旧 worker 在标签离开项目环境后仍返回相同 page_id，但不再发送 target_id。
    return {}, threading.Lock()


def target_pages(status):
    """用同一 worker 已证实的标签身份回读当前位置，关闭的标签从记录移除。"""
    pages = status.get("pages", [])
    known, lock = _worker_pages(status.get("pid"))
    with lock:
        active = {page["page_id"] for page in pages if page.get("page_id")}
        for key in known.keys() - active:
            del known[key]
        result = {}
        for page in pages:
            page_id = page.get("page_id")
            target = page.get("target_id")
            if target and page_id:
                known[page_id] = target
            if target or page_id in known:
                result[target or known[page_id]] = page
        return result


def _registered_targets(path, parallel, status):
    if path is None and status.get("pool_status", {}).get("pool_id"):
        return [slot["target_id"] for slot in status["pool_status"]["slots"]]
    pin = (status.get("execution_pin") or {}).get("target_id") or status.get("required_target_id")
    return parallel.get("target_ids") or [pin]


def project_targets(defaults, environment):
    """只有同环境时才使用用户保存的默认标签。"""
    saved = defaults.get("environment", "")
    return defaults.get("targets", []) if environment and saved.rstrip("/") == environment.rstrip("/") else []


def switch_browser_tab(product, path, target, *, defaults=None):
    """人工点击后重新核对批次绑定和当前连接，再切到指定标签。"""
    if not isinstance(target, str) or not target:
        raise WorkspaceError("请指定要切换的标签。")
    state = read_object(path / "queue.json") if path else {}
    try:
        service = project_service(product, path, state, (defaults or {}).get("environment"))
        status = service.status(include_slots=path is None, tab_addresses=True)
        if status["status"] not in CONNECTED:
            raise WorkspaceError("浏览器连接不可用，请检查连接。", 409)
        if "workbench_tab_switch" not in status.get("capabilities", []):
            raise WorkspaceError("当前 Runner 浏览器连接版本较旧，更新连接后可切换标签。", 409)
        targets = project_targets(defaults or {}, service.config["environment"]) if path is None else []
        if target not in (targets or _registered_targets(path, state.get("parallel") or {}, status)):
            raise WorkspaceError("该标签已不在当前绑定中，请刷新后核对。", 409)
        page = target_pages(status).get(target, {})
        if not matching_page(page, service.config["environment"]):
            raise WorkspaceError("该标签已关闭或已离开项目测试环境。", 409)
        return service.switch_workbench_tab(target, worker_pid=status["pid"])
    except WorkerOperationRejected as error:
        if error.reason == "workbench_tab_unavailable":
            raise WorkspaceError("该标签已关闭或已离开项目测试环境。", 409) from error
        if error.reason == "workbench_tab_result_unknown":
            raise WorkspaceError("Chrome 未确认切换结果，请查看当前标签。", 502) from error
        raise WorkspaceError("Chrome 暂时无法切换到该标签。", 502) from error
    except ServiceError as error:
        if str(error) in {"WORKER_RPC_TIMEOUT", "WORKBENCH_TAB_RECEIPT_INVALID"}:
            raise WorkspaceError("Chrome 未确认切换结果，请查看当前标签。", 502) from error
        raise WorkspaceError("浏览器连接不可用，请检查连接。", 409) from error


def browser_board(product, path, occupied=(), *, choose=False, defaults=None, allow_idle_foreign_pool=False, environment=None):
    """通过原 worker 读取标签和实际租约；探测失败显示未知，不创建或重连标签。"""
    state = read_object(path / "queue.json") if path else {}
    environment = queue_environment(state) if path else environment or (defaults or {}).get("environment")
    parallel = state.get("parallel") or {}
    targets = parallel.get("target_ids", [])
    board = {
        "connection": "UNCONFIGURED",
        "capacity": len(targets) or 1,
        "idle": None,
        "slots": [],
        "pool": bool(targets),
    }
    if environment:
        board["environment"] = environment
    if path and environment:
        board["target_url"] = next(
            (
                url for task in state.get("tasks", {}).values()
                if (
                    task.get("status") in {"ready", "running"}
                    or (task.get("result") or {}).get("dispatch_preflight")
                )
                and (url := task.get("spec", {}).get("start_url"))
                and tab_address(url) == url
                and matching_page({"eligible": True, "target_id": "plan", "url": url}, environment)
            ),
            environment,
        )
    try:
        service = project_service(product, path, state, environment)
        board["environment"] = service.config["environment"]
        status = service.status(include_slots=True, tab_addresses=True)
    except ServiceError as error:
        status = error.public()
    board["connection"] = status["status"]
    if status["status"] not in CONNECTED:
        return board
    board["tab_switch_supported"] = "workbench_tab_switch" in status.get("capabilities", [])
    live = status.get("pool_status", {})
    if status.get("task_pool_configured") and "pool_id" not in live:
        board["connection"] = "SLOTS_UNKNOWN"
        return board
    preferred = project_targets(defaults or {}, board.get("environment")) if path is None else []
    if preferred:
        targets = preferred
        board.update(capacity=len(targets), pool=True)
    elif path is None and live.get("pool_id"):
        targets = [s["target_id"] for s in live.get("slots", [])]
        parallel = {"pool_id": live["pool_id"]}
        board.update(capacity=len(targets), pool=True)
    registered = preferred or _registered_targets(path, parallel, status)
    pages = target_pages(status)
    leases = {s["target_id"]: s for s in live.get("slots", [])}
    pool_busy = not allow_idle_foreign_pool or not leases or any(
        slot.get("busy") or slot.get("lease") for slot in leases.values()
    )
    reserved = {
        t["browser_assignment"]["target_id"]: t["id"]
        for t in state.get("tasks", {}).values()
        if t.get("browser_assignment") and not t.get("browser_release")
    }
    matching_tabs = [
        page
        for page in status.get("pages", [])
        if matching_page(page, service.config["environment"])
    ]
    board["matching_tabs"] = len(matching_tabs)
    # 项目标签和调度槽位分别展示。可见标签不会自动加入当前批次。
    unbound_tabs = [
        {
            "state": "未绑定",
            "task": None,
            "target": page["target_id"],
            "url": page.get("url"),
            "title": page.get("title"),
            "can_switch": False,
        }
        for page in matching_tabs
        if page["target_id"] not in registered
    ]
    if unbound_tabs:
        board["unbound_tabs"] = unbound_tabs
    if choose:
        board["candidates"] = [
            {
                "target": p["target_id"],
                "title": p.get("title") or "未命名标签",
                "url": p["url"],
                "selection": p["selection"],
                "occupied": bool(
                    p.get("controlled_child")
                    or p["target_id"] in reserved
                    or leases.get(p["target_id"], {}).get("lease")
                    or leases.get(p["target_id"], {}).get("busy")
                    or p["target_id"] in occupied
                ),
            }
            for p in matching_tabs
        ]
    running = [t for t in state.get("tasks", {}).values() if t["status"] == "running"]
    for target in registered:
        probe = leases.get(target, {})
        page = pages.get(target, {})
        task = (probe.get("lease") or {}).get("task_id") or reserved.get(target)
        if not targets and running:
            task = running[0]["id"]
        if (not preferred and pool_busy and live.get("pool_id")
                and live["pool_id"] != parallel.get("pool_id")):
            label = "其他批次占用"
        elif target and not page:
            label = "页面不可用 · 租约保留" if probe.get("lease") else "页面不可用"
        elif (
            task
            or probe.get("busy")
            or target in occupied
            or ((preferred or not targets) and "serial" in occupied)
        ):
            label = "已占用"
        elif not target:
            label = "未绑定"
        elif not page.get("eligible") or page.get("target_error"):
            label = "页面不可用"
        elif probe and not probe.get("ready"):
            label = "等待页面就绪"
        else:
            label = "空闲"
        board["slots"].append(
            {
                "state": label,
                "task": task,
                "target": target,
                "url": page.get("url"),
                "title": page.get("title"),
                "can_switch": board["tab_switch_supported"]
                and matching_page(page, service.config["environment"]),
            }
        )
    board["idle"] = sum(s["state"] == "空闲" for s in board["slots"])
    return board


class Launcher:
    """命令行和网页共用 TaskQueue 的领取事务；工作台启动过程按批次去重。"""

    def __init__(self, store, start=subprocess.Popen):
        self.store = store
        self.start = start
        self.lock = threading.RLock()
        self.processes = {}

    def connect(self, path, product, *, reconnect=False, occupied=(), environment=None):
        """复用已连接会话；只在点击时启动一次，重连仅替换已断开且属于本机的 worker。"""
        state = read_object(path / "queue.json") if path else {}
        with self.lock:
            try:
                service = project_service(product, path, state, environment, prepare=True)
                return self._connect_service(service, path, reconnect, occupied)
            except ServiceError as error:
                return {"connection": str(error)}

    def _connect_service(self, service, path, reconnect, occupied):
        status = service.status()
        if status["status"] in {"DISCONNECTED", "WORKER_FAILED"} and reconnect:
            if occupied or (path and self.activity(path)[0]):
                raise WorkspaceError("仍有任务占用浏览器，请先核对运行状态。", 409)
            if service.stop(disconnected_only=True)["status"] != "STOPPED":
                raise WorkspaceError("原连接仍被任务占用或归属未确认，已保留原连接。", 409)
            status = service.status()
        if status.get("can_start"):
            status = service.start()
        return {"connection": status["status"], "environment": service.config["environment"]}

    def bind_tabs(self, path, product, picks, occupied, *, project=None, environment=None):
        """用检索时的标签身份和 URL 指纹二次核对，在同一项目内绑定所选标签。"""
        if not isinstance(picks, list) or not 1 <= len(picks) <= 3:
            raise WorkspaceError("请选择一至三个标签。")
        if any(
            not isinstance(p, dict)
            or not isinstance(p.get("target"), str)
            or not isinstance(p.get("selection"), str)
            for p in picks
        ):
            raise WorkspaceError("标签选择无效，请重新检索。")
        ids = [p["target"] for p in picks]
        if len(set(ids)) != len(ids):
            raise WorkspaceError("同一个标签只能选择一次。")
        with self.lock, idle_batch(path):
            if (path and self.activity(path)[0]) or "serial" in occupied:
                raise WorkspaceError("调度器正在使用原标签，结束后可以更换。", 409)
            state = read_object(path / "queue.json") if path else {}
            defaults = self.store.browser_tabs(project, environment) if project else None
            board = browser_board(
                product, path, occupied, choose=True, defaults=defaults, environment=environment,
            )
            candidates = {p["target"]: p for p in board.get("candidates", [])}
            if any(
                not candidates.get(p["target"])
                or candidates[p["target"]]["selection"] != p["selection"]
                for p in picks
            ):
                raise WorkspaceError("标签已关闭、地址已变化或连接已更换，请重新检索核对。", 409)
            if any(candidates[target]["occupied"] for target in ids):
                raise WorkspaceError("选中的标签正在被任务使用，请选择空闲标签。", 409)
            if path is None:
                if not project:
                    raise WorkspaceError("请先选择测试项目。", 404)
                self.store.save_browser_tabs(project, board["environment"], ids)
                return {"bound": ids}
            parallel = state.get("parallel")
            current = [s["target"] for s in board["slots"] if s["target"]]
            if path and (parallel or len(ids) > 1 or current and current != ids):
                # 已有并行批次只更新自身的 target；运行时由原 worker 领取，不改其他批次的 pin。
                from runner_core.parallel_queue import verify_parallel_releases

                if not parallel:
                    try:
                        verify_parallel_releases(state)
                    except (Blocked, OSError, ValueError, KeyError) as error:
                        raise WorkspaceError(
                            "此批次的运行版本仅支持原单标签，请使用原绑定页。", 409
                        ) from error
                if any(
                    t.get("browser_assignment") and not t.get("browser_release")
                    for t in state.get("tasks", {}).values()
                ):
                    raise WorkspaceError("本批仍有需要核对的标签租约，请保留原绑定。", 409)
                if not parallel and any(
                    t.get("status") == "blocked" for t in state.get("tasks", {}).values()
                ):
                    raise WorkspaceError("此批次还有待核对的执行断点，请保留原来的页面。", 409)
                try:
                    TaskQueue(path, project_id=product).configure_parallel(
                        target_ids=ids,
                        environment=queue_environment(state) or board["environment"],
                        evidence="工作台人工核对标签标题和地址后绑定",
                    )
                except Blocked as error:
                    raise WorkspaceError(
                        "批次还有未释放的任务绑定，或计划环境与标签不一致。", 409
                    ) from error
            else:
                if board.get("pool") or any(s["state"] == "其他批次占用" for s in board["slots"]):
                    raise WorkspaceError("浏览器正在使用并行池，请选择具体批次绑定。", 409)
                try:
                    result = project_service(product, path, state).pin(target_id=ids[0])
                except ServiceError as error:
                    raise WorkspaceError(
                        "原标签绑定未释放，或页面发生了变化，请重新检索。", 409
                    ) from error
                if (result.get("execution_pin") or {}).get("target_id") != ids[0]:
                    raise WorkspaceError("Runner 尚未确认所选标签，请重新检索。", 409)
            return {"bound": ids}

    def open_and_bind_tab(self, path, product, project, url, occupied):
        """按空闲标签数后台打开目标 URL，将新页绑定到批次或项目。"""
        if not isinstance(url, str) or not url.strip() or len(url) > 4096:
            raise WorkspaceError("请输入完整的目标 URL")
        url = url.strip()
        try:
            parsed = urlsplit(url)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or "\\" in url
                or any(character.isspace() for character in url)
            ):
                raise ValueError("invalid_browser_url")
            host = parsed.hostname.encode("idna").decode()
            port = parsed.port
            if ":" in host:
                host = f"[{host}]"
            default_port = 443 if parsed.scheme == "https" else 80
            if port is not None and port != default_port:
                host = f"{host}:{port}"
            origin = f"{parsed.scheme}://{host}/"
        except ValueError as error:
            raise WorkspaceError("请输入完整的 HTTP 或 HTTPS 目标 URL") from error

        with self.lock:
            state = read_object(path / "queue.json") if path else {}
            defaults = self.store.browser_tabs(project)
            batch_environment = queue_environment(state)
            current = batch_environment or defaults.get("environment")
            address = {"eligible": True, "target_id": "url", "url": url}
            try:
                base = project_service(product, None, {})
                current = current or base.config["environment"]
                if batch_environment and matching_page(address, batch_environment):
                    environment = batch_environment
                elif matching_page(address, base.config["environment"]):
                    environment = base.config["environment"]
                else:
                    resolve = getattr(load_project(product).adapter, "browser_environment", None)
                    clean_url = parsed._replace(query="", fragment="").geturl()
                    registered_environment = resolve(clean_url) if resolve else None
                    environment = registered_environment or (
                        current if matching_page(address, current) else origin
                    )
                same_environment = environment.rstrip("/") == current.rstrip("/")
                change_batch = bool(
                    path and same_environment and not self.activity(path)[0]
                    and not any(
                        task["status"] == "blocked"
                        and not (task.get("result") or {}).get("dispatch_preflight")
                        or task.get("browser_assignment") and not task.get("browser_release")
                        for task in state.get("tasks", {}).values()
                    )
                )
                if change_batch:
                    from runner_core.parallel_queue import verify_parallel_releases

                    try:
                        verify_parallel_releases(state)
                    except (Blocked, OSError, ValueError, KeyError):
                        # 旧批次沿用原执行版本，新页仍可供该站点的后续任务使用。
                        change_batch = False
                source_count = None
                if not same_environment or (path and not change_batch):
                    source = browser_board(
                        product, path, occupied, defaults=defaults, environment=current
                    )
                    if any(
                        slot["target"] and slot["url"] and not slot["state"].startswith("页面不可用")
                        for slot in source["slots"]
                    ):
                        source_count = source["idle"]
                if source_count == 0:
                    raise WorkspaceError("当前没有空闲标签，等待任务释放后再连接", 409)
                service = (
                    project_service(product, path, state, prepare=True)
                    if change_batch
                    else environment_service(product, environment, base)
                )
            except (ServiceError, KeyError) as error:
                raise WorkspaceError("请先配置本项目的浏览器连接", 409) from error

            batch = path if change_batch else None
            with idle_batch(batch):
                return self._open_available_tabs(
                    service, batch, state if change_batch else {}, product, project,
                    url, occupied, source_count=source_count, follow_project=bool(path and not batch),
                )

    def _open_available_tabs(
        self, service, path, state, product, project, url, occupied, *,
        source_count, follow_project,
    ):
        """只替换空闲绑定，逐一确认回执并保留已打开的部分结果。"""
        environment = service.config["environment"]
        scope = {"environment": environment, "follow_project": follow_project}
        try:
            status = service.status(include_slots=True, tab_addresses=True)
            connection = status["status"]
            if connection not in CONNECTED:
                return {**self._connect_service(service, path, True, occupied), **scope}
        except ServiceError as error:
            raise WorkspaceError("暂时无法连接浏览器，请刷新后重试", 409) from error

        pool = status.get("pool_status", {})
        if status.get("task_pool_configured") and "pool_id" not in pool:
            raise WorkspaceError("暂时无法核对原有标签，请刷新后重试", 409)
        defaults = self.store.browser_tabs(project, environment) if not path else {}
        registered = project_targets(defaults, environment) or _registered_targets(
            path, state.get("parallel") or {}, status
        )
        pages = target_pages(status)
        slots = {slot["target_id"]: slot for slot in pool.get("slots", [])}
        reserved = set(occupied)
        reserved.update(target for target, slot in slots.items() if slot.get("lease") or slot.get("busy"))
        reserved.update(target for target, page in pages.items() if page.get("controlled_child"))
        if "serial" in occupied:
            reserved.add((status.get("execution_pin") or {}).get("target_id"))
        current = [
            target for target in registered
            if target and (target in reserved or matching_page(pages.get(target, {}), environment))
        ]
        idle = [
            target for target in current
            if target not in reserved and (target not in slots or slots[target].get("ready"))
        ]
        count = (len(idle) if current else 3) if source_count is None else source_count
        count = min(count, 3 - (len(current) - len(idle)))
        if count <= 0:
            raise WorkspaceError("当前没有空闲标签，等待任务释放后再连接", 409)

        opened = []
        problem = None
        excluded = set(pages) | set(current) | (reserved - {None})
        for _ in range(count):
            try:
                result = service.open(url=url, exclude=sorted(excluded))
                if not (target := result.get("target_id")):
                    if not opened:
                        return {"connection": result["status"], **scope}
                    problem = "浏览器连接已中断"
                    break
                if (
                    target in excluded
                    or not result.get("created")
                    or result.get("background") is not True
                ):
                    problem = "Chrome 未确认新标签的后台打开结果"
                    break
            except WorkerOperationRejected as error:
                problem = {
                    "open_tab_delivery_unknown": "Chrome 未确认打开结果",
                    "open_tab_existing_target_not_unique": "出现多个同址标签，Chrome 未确认新标签",
                }.get(error.reason, "Chrome 无法打开该目标 URL")
                break
            except ServiceError:
                problem = "打开结果未确认"
                break
            opened.append(target)
            excluded.add(target)

        if not opened:
            raise WorkspaceError(problem + "，请在「选择标签」中核对", 409)
        replaced = set(idle[:len(opened)])
        targets = [target for target in current if target not in replaced] + opened
        if path:
            try:
                TaskQueue(path, project_id=product).configure_parallel(
                    target_ids=targets,
                    environment=queue_environment(state) or environment,
                    evidence="工作台按空闲数打开目标 URL 并绑定",
                )
            except Blocked as error:
                raise WorkspaceError(
                    "标签已打开，批次绑定有变化，请通过「选择标签」核对", 409
                ) from error
        else:
            self.store.save_browser_tabs(project, environment, targets)
        response = {
            "connection": connection, "bound": targets, "target": opened[-1],
            "opened": len(opened), **scope,
        }
        if problem:
            response["message"] = f"已连接 {len(opened)}/{count} 个标签。{problem}，请核对未连接的标签。"
        return response

    def apply_project_tabs(self, path, product, project, occupied=()):
        """在未手动绑定的批次使用项目默认标签，仅复用当前可用目标。"""
        state = read_object(path / "queue.json")
        history = state.get("parallel_history") or []
        from_project = history and history[-1].get("evidence") == "工作台项目默认标签"
        if (state.get("parallel") and not from_project) or self.activity(path)[0]:
            return
        environment = queue_environment(state)
        defaults = self.store.browser_tabs(project, environment)
        expected = project_targets(defaults, environment)
        if not expected:
            return
        if any(task["status"] == "blocked" or task.get("browser_assignment") and not task.get("browser_release")
               for task in state.get("tasks", {}).values()):
            return
        if "serial" in occupied:
            raise WorkspaceError("原单标签任务仍在执行，请等它释放浏览器后再启动此批次。", 409)
        board = browser_board(product, path, occupied, choose=True)
        available = {item["target"] for item in board.get("candidates", []) if not item["occupied"]}
        targets = [target for target in expected if target in available]
        if not targets:
            raise WorkspaceError("当前项目已选标签不可用，请在浏览器连接区重新选择。", 409)
        if targets == (state.get("parallel") or {}).get("target_ids"):
            return
        from runner_core.parallel_queue import verify_parallel_releases

        try:
            verify_parallel_releases(state)
            with idle_batch(path):
                TaskQueue(path, project_id=product).configure_parallel(
                    target_ids=targets, environment=environment, evidence="工作台项目默认标签",
                )
        except (Blocked, OSError, ValueError, KeyError) as error:
            raise WorkspaceError("本批运行版本或标签状态无法使用项目默认标签，请核对后重试。", 409) from error

    def activity(self, path):
        child = self.processes.get(path)
        heartbeat = read_object(path / "queue-heartbeat.json")
        active = (
            not str(heartbeat.get("state", "")).startswith("stopped:")
            and alive(heartbeat.get("pid")) is True
        )
        starting = child is not None and child.poll() is None
        return bool(starting or active), not active or bool(heartbeat.get("live_dispatch"))

    def routes(self, path, product, known=""):
        """按已规划的任务顺序列出路线和可领取性，不重编译或派发。"""
        active, supported = self.activity(path)
        child = self.processes.get(path)
        failed = bool(child and child.poll() not in {None, 0})
        stopped = (path / "STOP").exists()
        version = f"{path.stat().st_ino}-{(path / 'queue.json').stat().st_mtime_ns}-{active}-{supported}-{failed}-{stopped}"
        if known == version:
            return {"unchanged": True}
        state = read_object(path / "queue.json")
        control = state.get("dispatch", {})
        routes = []
        for ordinal, (key, task) in enumerate(state.get("tasks", {}).items(), 1):
            plan = read_object(path / "runs" / key / "plan.json")
            title, _ = task_title(product, task, plan, ordinal)
            steps = task_flow(product, plan, {}, task.get("spec"), task["status"])["steps"]
            reconciled = bool(reconciled_steps(task, plan))
            archived = bool(task.get("attempt_archive"))
            reason = (
                eligibility(state, key, check_capacity=False)
                if task["status"] == "ready" and not archived else None
            )
            result = task.get("result") or {}
            preflight = result.get("dispatch_preflight") if task["status"] == "blocked" else None
            if preflight:
                reason = BROWSER_TARGET_MISMATCH
            routes.append(
                {
                    "id": key,
                    "title": title,
                    "status": "archived" if archived else "completed" if reconciled else task["status"],
                    **({"reconciled": True} if reconciled else {}),
                    "steps": [s["title"] for s in steps],
                    "reason": reason,
                    **({"block_detail": preflight["message"]} if preflight else {}),
                    "requested": key in control.get("requested", []),
                    "pausing": task["status"] == "running" and bool(task.get("operator_pause")),
                }
            )
        heartbeat = read_object(path / "queue-heartbeat.json")
        return {
            "outcome": None if active else heartbeat.get("state"),
            "version": version,
            "automatic": control.get("automatic", active),
            "active": active,
            "supported": supported,
            "routes": routes,
            "stopped": stopped,
            "launch_failed": failed,
        }

    def mode(self, path, product, enabled, *, expected_version=None):
        if type(enabled) is not bool:
            raise WorkspaceError("请选择打开或关闭自动接续")
        with self.lock:
            if expected_version is not None and not self.routes(path, product, expected_version).get("unchanged"):
                raise WorkspaceError("批次已更新，请核对最新路线后重新确认", 409)
            active, supported = self.activity(path)
            if not supported:
                raise WorkspaceError("此批次仍由旧调度进程运行，结束后可切换接续", 409)
            return TaskQueue(path, project_id=product).update_dispatch(
                automatic=enabled, active=active
            )

    def launch(self, path, product, *, armed=False, route=None, expected_version=None,
               resume_requested=False, project=None, occupied=()):
        """先持久化手选路线，再复用或启动本批调度进程。"""
        if armed is not True:
            raise WorkspaceError("请确认运行此队列")
        with self.lock:
            if expected_version is not None and not self.routes(path, product, expected_version).get("unchanged"):
                raise WorkspaceError("批次已更新，请核对最新路线后重新确认", 409)
            if route is not None and project and not self.activity(path)[0]:
                blocked = self._check_execution_target(path, product, project, route, occupied)
                if blocked:
                    return blocked
            if project:
                self.apply_project_tabs(path, product, project, occupied)
            state = read_object(path / "queue.json")
            config = browser_config(product, path, state)
            browser = read_object(config)
            if not browser.get("session_file"):
                raise WorkspaceError("该产品尚未配置 Runner 浏览器会话，请先完成产品配置")
            environment = queue_environment(state)
            if environment and browser.get("environment", "").rstrip("/") != environment.rstrip(
                "/"
            ):
                raise WorkspaceError("当前浏览器配置与本批测试环境不一致", 409)
            active, supported = self.activity(path)
            if active and (route is None or not supported):
                raise WorkspaceError("该队列已有执行进程", 409)
            if state.get("blocking_item") or (path / "STOP").exists():
                raise WorkspaceError("该队列当前暂停，请先核查原卡点", 409)
            if not any(
                t["status"] == "ready" and not t.get("attempt_archive")
                for t in state.get("tasks", {}).values()
            ):
                raise WorkspaceError("该队列没有可运行的待执行任务", 409)
            queue = TaskQueue(path, project_id=product)
            try:
                if route is not None:
                    if not isinstance(route, str):
                        raise WorkspaceError("请选择一条已规划的路线")
                    queue.update_dispatch(requested=[route], active=active, fresh=not active)
                elif not state.get("dispatch", {}).get("automatic", True):
                    capacity = len(state.get("parallel", {}).get("target_ids", [])) or 1
                    selected = (
                        state["dispatch"].get("requested", []) if resume_requested else state["tasks"]
                    )
                    ready = [key for key in selected if eligibility(state, key) is None]
                    queue.update_dispatch(requested=ready if resume_requested else ready[:capacity],
                                          fresh=True)
                else:
                    queue.update_dispatch(automatic=True, fresh=not resume_requested)
            except Blocked as error:
                raise WorkspaceError("该路线现在无法领取，请刷新查看依赖和运行状态", 409) from error
            if active:
                return {"accepted": True}
            with (self.store.directory / "queue-launch.log").open("ab") as output:
                child = self.start(
                    [
                        sys.executable,
                        str(ROOT / "runner.py"),
                        "queue",
                        "run",
                        "--queue",
                        str(path),
                        "--project",
                        product,
                        "--config",
                        str(config),
                    ],
                    cwd=ROOT,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                )
            self.processes[path] = child
            return {"pid": child.pid}

    def _check_execution_target(self, path, product, project, route, occupied):
        """点击执行时先核对当前绑定，确知网址不匹配才记为未派发的阻塞。"""
        state = read_object(path / "queue.json")
        task = state.get("tasks", {}).get(route, {}) if isinstance(route, str) else {}
        preflight = (
            (task.get("result") or {}).get("dispatch_preflight")
            if task.get("status") == "blocked" else None
        )
        if task.get("status") != "ready" and not preflight:
            raise WorkspaceError("请选择仍在待执行的路线", 409)
        expected = queue_environment(state)
        if not expected:
            return None
        batch_board = browser_board(product, path, occupied)
        if any(
            matching_page({"eligible": True, "target_id": slot["target"], "url": slot["url"]}, expected)
            and slot["state"] != "页面不可用"
            for slot in batch_board["slots"]
        ):
            if preflight:
                with idle_batch(path):
                    TaskQueue(path, project_id=product).resolve_block(
                        route, category="executor", decision="resume_same",
                        cause="本批已连接路线所需站点，原入口阻塞未派发操作",
                        evidence=batch_board.get("target_url") or expected,
                    )
            return None
        if preflight:
            return {"blocked": True, "message": preflight["message"]}

        saved = self.store.browser_tabs(project, expected)
        candidate = saved or self.store.browser_tabs(project)
        project_board = browser_board(product, None, occupied, defaults=candidate)
        urls = list(dict.fromkeys(
            slot["url"] for slot in project_board["slots"] if slot["target"] and slot["url"]
        ))
        if any(
            matching_page({"eligible": True, "target_id": "project-tab", "url": url}, expected)
            for url in urls
        ):
            return None
        if not urls or not candidate.get("targets"):
            raise WorkspaceError("请先连接本批目标 URL 对应的标签页", 409)

        target_url = batch_board.get("target_url") or expected
        message = f"当前绑定 {'、'.join(urls)}，路线需要 {target_url}。未派发任何操作。"
        try:
            with idle_batch(path):
                TaskQueue(path, project_id=product).block_before_dispatch(
                    route, reason=f"{BROWSER_TARGET_MISMATCH}: {message}",
                    evidence={"message": message, "expected_url": target_url, "observed_urls": urls},
                )
        except Blocked as error:
            raise WorkspaceError("路线状态已变化，请刷新后核对", 409) from error
        return {"blocked": True, "message": message}
