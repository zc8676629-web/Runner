"""本机工作台 API，连接 Runner 状态、草稿版本、图文证据和 Gitee 适配器。"""

import asyncio
import json
import logging
import re
import threading
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from dashboard_data import DashboardData, task_case_results, workflow_chains, workflow_progress
from dashboard_labels import products
from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from queue_status import read_object

from . import case_results, documents
from . import gitee_bug as gitee
from .casebooks import (
    inline_scripts,
    inspect_book,
    linked_view,
    render_book,
    standalone_copy,
    workspace_theme,
)
from .dispatch import Launcher, browser_board, browser_target_environment, queue_environment, switch_browser_tab
from .image_marks import marked_picture
from .local_findings import LocalFindings
from .remote import GiteeWorkspace
from .reports import ReportBuilder
from .retention import RETENTION_SECONDS, SWEEP_INTERVAL, prune_evidence
from .step_images import StepImages
from .store import WorkspaceError, bug_assignment, required_text
from .test_set import BATCH_SOURCE, TestSet

ROOT = Path(__file__).resolve().parents[2]
SOURCE_ROOTS = [ROOT / "local/queues"]
TASK_BUG_NUMBER = re.compile(r"\bBug\s+#?([0-9]{1,9})\b", re.I)


def task_bug_index(rows):
    """以项目内编号、缺陷来源和具体任务索引 Bug，避免逐任务查数据库。"""
    by_number, by_finding, by_task = {}, {}, defaultdict(list)
    for row in rows:
        source = row["source"]
        by_number[row["number"]] = bug = {
            "number": row["number"], "status": row["status"],
        }
        if origin := source.get("runner_record"):
            by_finding[origin] = bug
        if source.get("queue") and source.get("task"):
            by_task[source["queue"], source["task"]].append(bug)
    return by_number, by_finding, by_task


def link_task_bugs(task, queue, index):
    """用明确的任务来源、报告关联或任务标题里已写明的项目内编号匹配。"""
    by_number, by_finding, by_task = index
    bugs = list(by_task.get((queue, task["id"]), []))
    bugs.extend(by_finding[ref] for ref in task.get("finding_refs", []) if ref in by_finding)
    if task["status"] in {"completed", "blocked", "archived"}:
        for number in TASK_BUG_NUMBER.findall(task["title"]):
            if bug := by_number.get(int(number)):
                bugs.append(bug)
    if not bugs:
        return task
    matches = {bug["number"]: bug for bug in bugs}
    return {**task, "bugs": [matches[number] for number in sorted(matches)]}


class Monitor:
    """为所有浏览器标签页共用 Runner 状态缓存和单次采样。"""

    def __init__(self, store, roots):
        self.store = store
        self.initial_roots = tuple(Path(root).resolve() for root in roots)
        self.dashboard = DashboardData(self.initial_roots, discovery_interval=4)
        self.local_findings = LocalFindings(store)
        self.lock = threading.RLock()
        self.groups = {None: []}
        self.versions = {}
        self.case_links = {}
        self.bug_links = {}
        self.next_full = 0

    def tick(self):
        """发现新关联队列时立刻采样，读取历史队列复用现有缓存。"""
        with self.lock:
            batches = self.store.batches()
            sources = self.store.sources()
            watched = [(Path(source["path"]), source) for source in sources]
            roots = tuple(
                dict.fromkeys(
                    [
                        *self.initial_roots,
                        *(root for root, _ in watched),
                        *(Path(row["path"]) for row in batches),
                    ]
                )
            )
            roots_changed = roots != self.dashboard.roots
            if roots_changed:
                self.dashboard.roots = roots
                self.dashboard.next_discovery = 0
            now = time.monotonic()
            indexes = {row["path"]: row for row in batches}
            if roots_changed or now >= self.next_full:
                queues = self.dashboard.overview()["queues"]
                self.local_findings.scan(sources)
                self.next_full = now + 4
            else:
                queues = [
                    self.dashboard.queue(row["id"])
                    if row["workspace"] or any(task["status"] == "running" for task in row["tasks"])
                    else row
                    for row in self.groups[None]
                    if row["id"] in self.dashboard.queues
                ]
            groups = {None: []}
            versions = self.store.project_updates()
            links_by_project = {}
            bugs_by_project = {}
            for queue in sorted(
                queues, key=lambda row: row["activity"] or row["modified"] or 0, reverse=True
            ):
                path = self.dashboard.queues[queue["id"]]
                batch = indexes.get(str(path))
                owner = next(
                    (
                        source
                        for root, source in watched
                        if queue["project"] == source["product"] and path.is_relative_to(root)
                    ),
                    None,
                )
                workspace = batch["project"] if batch else owner["project"] if owner else None
                row = {
                    **queue,
                    "title": (batch["title"] if batch else "") or queue["title"],
                    "named_batch": bool(batch and batch["title"]),
                    "workspace": workspace,
                    "source": batch["source"] if batch else "Runner 实际执行" if owner else "",
                }
                if batch and batch["source"] == BATCH_SOURCE:
                    if workspace not in links_by_project:
                        version = versions.get(workspace, 0)
                        cached = self.case_links.get(workspace)
                        if not cached or cached[0] != version:
                            cached = (version, case_results.test_set_links(self.store, workspace))
                        links_by_project[workspace] = cached
                    links = links_by_project[workspace][1]
                    row["tasks"] = [
                        self.link_cases(item, links.get((str(path), item["id"]), []))
                        for item in row["tasks"]
                    ]
                if workspace:
                    if workspace not in bugs_by_project:
                        version = versions.get(workspace, 0)
                        cached = self.bug_links.get(workspace)
                        if not cached or cached[0] != version:
                            cached = (version, task_bug_index(self.store.task_bug_summaries(workspace)))
                        bugs_by_project[workspace] = cached
                    row["tasks"] = [
                        link_task_bugs(task, row["id"], bugs_by_project[workspace][1])
                        for task in row["tasks"]
                    ]
                groups[None].append(row)
                if workspace:
                    groups.setdefault(workspace, []).append(row)
            self.versions = {
                key: self.versions.get(key, 0) + (groups.get(key, []) != self.groups.get(key, []))
                for key in self.groups.keys() | groups.keys() | self.versions.keys()
            }
            self.groups = groups
            self.case_links = links_by_project
            self.bug_links = bugs_by_project

    @staticmethod
    def link_cases(task, associations):
        """补上已执行路线的用例链接，已核验结论优先。"""
        if not associations or task.get("run_status", task["status"]) not in {"completed", "blocked"}:
            return task
        results = task.get("case_results", [])
        known = {case["case_id"] for case in results}
        return {
            **task,
            "case_results": [*results, *(
                case for case in associations if not {case["case_id"], case["case_code"]} & known
            )],
        }

    def overview(self, project=None):
        """按项目返回任务，兼容旧的未分组队列视图。"""
        queues = self.groups.get(project, [])
        choices = products()
        if project:
            product = self.store.project(project)["product"]
            choices = {
                product: choices.get(product, "手工测试" if product == "manual" else "未登记产品")
            }
        workflows = workflow_chains(queues)
        rows = {(queue["id"], row["id"]): row for queue in queues for row in queue["tasks"]}
        for chain in workflows:
            chain["progress"] = workflow_progress(
                [rows[tuple(ref)] for ref in chain["segments"]], rows[tuple(chain["current"])]
            )
        return {
            "queues": queues,
            "workflows": workflows,
            "version": self.versions.get(project, 0),
            "products": [{"id": key, "name": value} for key, value in choices.items()],
        }

    def task(self, queue, task, project=None):
        """确认队列确实属于当前项目，返回具体任务与事件。"""
        if not any(row["id"] == queue for row in self.overview(project)["queues"]):
            raise WorkspaceError("该队列未关联此项目", 404)
        with self.lock:
            details = self.dashboard.detail(queue, task)
            if details is None:
                raise WorkspaceError("该队列没有此任务", 404)
            if project:
                run = self.dashboard.queues[queue] / "runs" / task
                details["case_results"] = task_case_results(run)
                links = self.case_links.get(project, (None, {}))[1]
                details = self.link_cases(details, links.get((str(run.parent.parent), task), []))
                details["linked_bugs"] = [
                    {"id": bug["id"], "title": bug["draft"]["title"], "phase": bug["phase"]}
                    for bug in self.store.task_bugs(project, queue, task)
                ]
            return details

    def workflow(self, queue, task, project=None):
        """把同一对象的接续呈现在原任务下，保留实际运行段及其独立状态。"""
        with self.lock:
            scope = self.overview(project)
            ref = [queue, task]
            chain = next((item for item in scope["workflows"] if ref in item["segments"]), None)
            if not chain:
                return self.task(queue, task, project)
            current = chain["current"]
            details = self.task(*current, project)
            sections = []
            results = {}
            for segment in chain["segments"]:
                batch, name = segment
                data = details if segment == current else self.dashboard.detail(batch, name)
                if data is None:
                    continue
                for item in data["case_results"]:
                    results[item["case_id"]] = item
                sections.append(
                    {
                        "title": data["title"],
                        "status": data["status"],
                        "flow": data["flow"],
                        "reason": data.get("reason"),
                        "dispatch": data.get("dispatch"),
                        "archive_reason": data.get("archive_reason"),
                        "block_review": data.get("block_review"),
                        "block_resolution": data.get("block_resolution"),
                        "current": segment == current,
                        "origin": segment == chain["root"],
                        "source": segment,
                    }
                )
            root_queue, root_task = chain["root"]
            original = next(
                row
                for batch in scope["queues"]
                if batch["id"] == root_queue
                for row in batch["tasks"]
                if row["id"] == root_task
            )
            return {
                **details,
                **chain["progress"],
                "title": original["title"],
                "description": original["description"],
                "case_results": list(results.values()),
                "segments": sections,
                "source_queue": current[0],
                "source_task": current[1],
                "source_batch_name": next(
                    item["name"] for item in scope["queues"] if item["id"] == current[0]
                ),
            }

    def queue_path(self, queue, project):
        """将一个已发现的绑定队列转换成 Runner 的实际目录。"""
        with self.lock:
            if not any(item["id"] == queue for item in self.groups.get(project, [])):
                raise WorkspaceError("请先关联该队列，再从本项目运行", 404)
            return self.dashboard.queues[queue]


def create_app(store, assets, *, roots=None, client_factory=gitee.Client):
    """构建可从干净检出运行且可注入模拟 Gitee 的 FastAPI 应用。"""
    monitor = Monitor(store, SOURCE_ROOTS if roots is None else roots)
    remote = GiteeWorkspace(store, client_factory)

    def read_case_results(project, queue):
        with monitor.lock:
            path = monitor.queue_path(queue, project)
            batch = next(batch for batch in monitor.groups[project] if batch["id"] == queue)
        return case_results.summarize(store, project, batch, path)

    reports = ReportBuilder(store, remote, read_case_results)
    launcher = Launcher(store)
    test_set = TestSet(store, launcher)
    step_images = StepImages(
        store, [ROOT / "local"] if roots is None else roots, monitor.local_findings.screenshot_marks
    )
    image_review_lock = threading.Lock()
    signal = asyncio.Event()
    current = ({}, {})

    async def sample():
        nonlocal signal, current
        while True:
            try:
                await asyncio.to_thread(monitor.tick)
                state = (monitor.versions, await asyncio.to_thread(store.project_updates))
                if state != current:
                    current = state
                    signal.set()
                    signal = asyncio.Event()
            except (OSError, ValueError):
                # 一次采样失败保留上次数据，下一次重新读取。
                pass
            await asyncio.sleep(0.5)

    def sweep():
        from runner_core.engine import atomic_json

        with monitor.lock:
            queue_runs = [
                monitor.dashboard.queues[row["id"]] / "runs" for row in monitor.groups.get(None, [])
                if row["workspace"] and row["id"] in monitor.dashboard.queues
            ]
        owned = list(monitor.initial_roots) if roots is not None else []
        if roots is None and store.directory == ROOT / "local/workbench":
            owned.append(ROOT / "local")
        report = prune_evidence([*owned, *queue_runs], apply=True)
        atomic_json(store.directory / "evidence-retention.json", report)

    async def maintain_evidence():
        while True:
            try:
                await asyncio.to_thread(sweep)
            except OSError:
                logging.getLogger(__name__).exception("本轮执行证据清理未完成")
            await asyncio.sleep(SWEEP_INTERVAL)

    def review_images():
        with monitor.lock:
            jobs = [
                (monitor.dashboard.queues[row["id"]] / "runs" / task["id"], row["workspace"], row["id"], task["id"])
                for row in monitor.groups.get(None, [])
                if row["workspace"]
                for task in row["tasks"]
                if task["status"] in {"completed", "blocked"}
            ]
        cutoff = time.time() - RETENTION_SECONDS
        for run, project, queue, task in jobs:
            # 历史任务未启用此策略，无需反复读取计划和报告。
            try:
                if (run / "evidence" / "summary.json").stat().st_mtime < cutoff:
                    continue
            except FileNotFoundError:
                continue
            try:
                with image_review_lock:
                    step_images.reconcile(
                        run, project, linked=bool(store.task_bugs(project, queue, task))
                    )
            except (OSError, ValueError, WorkspaceError):
                logging.getLogger(__name__).exception("暂未完成本轮步骤截图复核")

    async def maintain_image_reviews():
        while True:
            await asyncio.to_thread(review_images)
            await asyncio.sleep(30)

    def dispatch_test_set():
        with monitor.lock:
            discovered = [(monitor.dashboard.queues[row["id"]], row)
                          for row in monitor.groups[None] if row["id"] in monitor.dashboard.queues]
        test_set.dispatch(discovered)

    async def maintain_test_set():
        while True:
            try:
                await asyncio.to_thread(dispatch_test_set)
            except (OSError, ValueError):
                logging.getLogger(__name__).exception("暂未完成测试集的自动派发检查")
            await asyncio.sleep(3)

    @asynccontextmanager
    async def lifespan(_app):
        await asyncio.to_thread(monitor.tick)
        sampling = asyncio.create_task(sample())
        retention = asyncio.create_task(maintain_evidence())
        images = asyncio.create_task(maintain_image_reviews())
        dispatching = asyncio.create_task(maintain_test_set())
        try:
            yield
        finally:
            sampling.cancel()
            retention.cancel()
            images.cancel()
            dispatching.cancel()
            await asyncio.gather(sampling, retention, images, dispatching, return_exceptions=True)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        host = request.headers.get("host", "")
        if not (
            host in {"127.0.0.1", "localhost"}
            or host.startswith(("127.0.0.1:", "localhost:"))
            and host.rsplit(":", 1)[1].isdigit()
        ):
            return JSONResponse({"error": "只允许从本机工作台访问"}, 403)
        if request.method not in {"GET", "HEAD"}:
            if request.headers.get("origin") != "http://" + host:
                return JSONResponse({"error": "请从当前本机工作台页面执行"}, 403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers.setdefault("Content-Security-Policy", (
            "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
            "img-src 'self' https://foruda.gitee.com; frame-ancestors 'none'; base-uri 'none'; "
            "frame-src 'self'; form-action 'self'"
        ))
        return response

    @app.exception_handler(WorkspaceError)
    async def workspace_error(_request, error):
        return JSONResponse({"error": str(error)}, error.status)

    @app.exception_handler(gitee.BugError)
    async def gitee_error(_request, error):
        return JSONResponse({"error": GiteeWorkspace.error_message(error)}, 400)

    @app.get("/")
    def index():
        return FileResponse(assets / "index.html")

    app.mount("/workbench-assets", StaticFiles(directory=assets, check_dir=False), name="assets")

    @app.get("/api/overview")
    def overview(workspace: str | None = None, known: int | None = None):
        with monitor.lock:
            if known == monitor.versions.get(workspace, 0):
                return {"unchanged": True}
            return monitor.overview(workspace)

    def image_run(queue, task, workspace):
        details = monitor.task(queue, task, workspace)
        with monitor.lock:
            return monitor.dashboard.queues[queue] / "runs" / details["id"]

    @app.get("/api/task-screenshot")
    def task_screenshot(queue: str, task: str, workspace: str, image: str):
        run = image_run(queue, task, workspace)
        return Response(step_images.image(run, image), media_type="image/jpeg")

    @app.get("/api/task-screenshot/drafts")
    def screenshot_drafts(workspace: str):
        return [{"id": bug["id"], "title": bug["draft"]["title"]}
                for bug in store.bugs(workspace) if not bug["phase"] and not bug["declined"]]

    @app.post("/api/task-screenshot/archive")
    def archive_task_screenshot(queue: str, task: str, workspace: str, payload: dict):
        step, bug = payload.get("step"), payload.get("bug")
        if not isinstance(step, str) or not isinstance(bug, str):
            raise WorkspaceError("请选择步骤与 Bug 草稿")
        run = image_run(queue, task, workspace)
        with image_review_lock:
            step_images.attach(run, workspace, step, bug)
        return {"saved": True}

    @app.post("/api/task-screenshot/review")
    def task_screenshot_review(queue: str, task: str, workspace: str, payload: dict):
        mode = payload.get("reviewed")
        if mode not in ("clean", "bugs"):
            raise WorkspaceError("请先确认测试复核结果")
        run = image_run(queue, task, workspace)
        with image_review_lock:
            step_images.reconcile(
                run, workspace, manual=mode, linked=bool(store.task_bugs(workspace, queue, task))
            )
        return {"reviewed": mode}

    @app.get("/api/task")
    def task(queue: str, task: str, workspace: str | None = None, workflow: bool = False):
        result = (
            monitor.workflow(queue, task, workspace)
            if workflow
            else monitor.task(queue, task, workspace)
        )
        if not workspace:
            return result
        try:
            book = documents.current(store, workspace, "cases")["content"]
        except WorkspaceError:
            book = None
        case_index = {}
        if book:
            for item in json.loads(inline_scripts(book)["workbench-data"])["cases"]:
                if isinstance(item, dict):
                    for key in (item.get("code"), item.get("id")):
                        if isinstance(key, str):
                            case_index[key] = item

        def link_case(check):
            if item := case_index.get(check["case_id"]):
                check.update(case_code=item.get("code"), title=item.get("title") or check.get("title"),
                             case_link=item.get("id") or item.get("code"))

        with monitor.lock:
            def decorate(flow, batch, name):
                run = monitor.dashboard.queues[batch] / "runs" / name
                for step in flow["steps"]:
                    for check in step.get("checks", []):
                        link_case(check)
                return step_images.decorate(run, flow, batch, name, workspace)

            batch, name = result.get("source_queue", queue), result.get("source_task", task)
            marker = decorate(result["flow"], batch, name)
            saved = list(marker.get("saved", {}).values())
            for segment in result.get("segments", []):
                section = decorate(segment["flow"], *segment.pop("source"))
                saved.extend(section.get("saved", {}).values())
            for item in saved:
                if item["bug"] not in {bug["id"] for bug in result.get("linked_bugs", [])}:
                    bug = store.bug(workspace, item["bug"])
                    result.setdefault("linked_bugs", []).append(
                        {"id": bug["id"], "title": bug["draft"]["title"], "phase": bug["phase"]}
                    )
            result["screenshot_review"] = marker.get("reviewed")
            for item in result.get("case_results", []):
                link_case(item)
            if result["status"] == "completed" and marker["temporary"]:
                if marker.get("saved"):
                    result["screenshot_review_action"] = "bugs"
                elif not result.get("linked_bugs") and not (
                    monitor.dashboard.queues[batch] / "runs" / name / "reviewed-findings.json"
                ).exists():
                    result["screenshot_review_action"] = "clean"
        return result

    @app.get("/api/events")
    async def events(request: Request, project: str | None = None):
        async def stream():
            last = None
            while not await request.is_disconnected():
                waiting = signal
                tasks, workspace = current
                version = (tasks.get(project, 0), workspace.get(project, 0))
                if version != last:
                    last = version
                    payload = json.dumps({"tasks": version[0], "project": version[1]})
                    yield f"event: workspace\ndata: {payload}\n\n"
                try:
                    await asyncio.wait_for(waiting.wait(), timeout=12)
                except TimeoutError:
                    yield ": keep-alive\n\n"

        return StreamingResponse(
            stream(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"}
        )

    @app.get("/api/projects")
    def list_projects():
        return store.projects()

    @app.get("/api/products")
    def list_products():
        return [{"id": key, "name": value} for key, value in products().items()]

    @app.post("/api/projects", status_code=201)
    def project_create(payload: dict):
        return store.create_project(
            payload.get("name"), payload.get("product"), payload.get("environment", "")
        )

    @app.get("/api/projects/{project}")
    def project_read(project: str, include_bugs: bool = True):
        return store.workspace(project, include_bugs=include_bugs)

    @app.get("/api/projects/{project}/casebook")
    def project_casebook(project: str, case: list[str] = Query(default=[])):
        item = documents.current(store, project, "cases")
        platform_save = documents.supports_platform_save(item["content"])
        html, policy = (
            documents.render_platform_book(item) if platform_save else render_book(store, project)
        )
        if case:
            html = linked_view(html, [key for key in case[:250] if len(key) <= 160])
        if case or platform_save:
            html = standalone_copy(html, item["content"])
            _, _, hashes = inspect_book(html)
            policy = re.sub(r"script-src [^;]+", "script-src " + hashes, policy, count=1)
        return HTMLResponse(html, headers={"Content-Security-Policy": policy})

    @app.get("/api/projects/{project}/casebook/data")
    def casebook_data(project: str):
        """读取正式用例数据及保存版本，供本地工具编辑和对账。"""
        item = documents.current(store, project, "cases")
        if not item["content"]:
            raise WorkspaceError("当前项目尚未绑定用例", 404)
        return {
            **documents.info(item, project, "cases"),
            "data": json.loads(inline_scripts(item["content"])["workbench-data"]),
        }

    @app.get("/api/projects/{project}/running-tabs")
    def running_tabs(project: str):
        """复用原浏览器连接，只返回当前执行任务绑定的实际标签地址。"""
        store.project(project)
        with monitor.lock:
            active = [(row, monitor.dashboard.queues[row["id"]])
                      for row in monitor.groups.get(project, [])
                      if any(t["status"] == "running" for t in row["tasks"])]
        found = []
        for row, path in active:
            board = browser_board(row["project"], path)
            tasks = {task["id"] for task in row["tasks"] if task["status"] == "running"}
            found.extend({"queue": row["id"], "task": slot["task"], "url": slot["url"],
                          "target": slot["target"], "can_switch": slot["can_switch"]}
                         for slot in board["slots"] if slot["task"] in tasks and slot.get("url")
                         and slot.get("state") != "其他批次占用")
        return found

    @app.put("/api/projects/{project}/casebook")
    def save_casebook(project: str, payload: dict):
        return documents.edit_cases(store, project, payload.get("base"), payload.get("data"))

    @app.get("/api/projects/{project}/documents/{kind}/export")
    def export_project_document(project: str, kind: str):
        """导出已保存的模板原文，跳过平台浏览器视图注入。"""
        item = documents.current(store, project, kind)
        if item["content"] is None:
            raise WorkspaceError("当前项目还没有可导出的文档", 404)
        name = store.project(project)["name"]
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name)[:100]
        title = "测试用例" if kind == "cases" else "测试报告"
        attachment = f'attachment; filename="{kind}.html"; filename*=UTF-8\'\'{quote(name + title + ".html")}'
        return Response(
            item["content"], media_type="text/html",
            headers={"Content-Disposition": attachment, "Content-Security-Policy": "sandbox"},
        )

    @app.get("/api/projects/{project}/report/options")
    def report_options(project: str, prepare: bool = False):
        return reports.options(project, prepare=prepare)

    @app.put("/api/projects/{project}/report/settings")
    def save_report_settings(project: str, payload: dict):
        return reports.save_settings(project, payload)

    @app.get("/api/projects/{project}/report/preview")
    def preview_report(project: str):
        return reports.preview(project)

    @app.post("/api/projects/{project}/report/generate")
    def generate_report(project: str, payload: dict):
        return reports.generate(project, payload)

    @app.get("/api/projects/{project}/report")
    def project_report(project: str):
        item = documents.current(store, project, "reports")
        if not item["content"]:
            raise WorkspaceError("当前项目还没有测试报告", 404)
        scripts = documents.report_scripts(item["content"])
        policy = (
            "sandbox allow-scripts allow-modals allow-popups allow-popups-to-escape-sandbox; "
            f"default-src 'none'; script-src {scripts}; style-src 'unsafe-inline'; "
            "img-src data: blob:; frame-ancestors 'self'; base-uri 'none'; form-action 'none'"
        )
        return HTMLResponse(
            workspace_theme(item["content"]), headers={"Content-Security-Policy": policy}
        )

    @app.put("/api/projects/{project}/name")
    def project_rename(project: str, payload: dict):
        return store.rename_project(project, payload.get("name"))

    @app.put("/api/projects/{project}/template")
    def project_template(project: str, payload: dict):
        return store.save_template(project, payload.get("version"), payload.get("template"))

    @app.get("/api/projects/{project}/available-queues")
    def project_available_queues(project: str):
        product = store.project(project)["product"]
        return [
            {"id": queue["id"], "name": queue["title"]}
            for queue in monitor.overview()["queues"]
            if queue["project"] == product and queue["workspace"] in {None, project}
        ]

    @app.get("/api/projects/{project}/test-set")
    def read_test_set(project: str):
        return test_set.list(project)

    @app.get("/api/projects/{project}/test-set/{test}/route")
    def preview_test_set_route(project: str, test: str):
        """预览实际准备执行的步骤。"""
        return test_set.preview(project, test)

    @app.post("/api/projects/{project}/test-set/{test}/enqueue")
    def enqueue_test_set(project: str, test: str, payload: dict):
        batch = payload.get("queue")
        if batch is not None and not isinstance(batch, str):
            raise WorkspaceError("请选择当前项目的批次")
        scope = monitor.queue_path(batch, project) if batch else None
        response = test_set.enqueue(
            project, test, scope,
            confirmation=payload.get("confirmation"),
            repeat_after=payload.get("repeat_after"),
        )
        monitor.tick()
        return response

    @app.post("/api/projects/{project}/test-set/{test}/cancel")
    def cancel_test_set(project: str, test: str, payload: dict | None = None):
        """由测试集撤回仍待领取的路线。"""
        test_set.cancel(project, test, task_id=(payload or {}).get("task"))
        monitor.tick()
        return {"cancelled": True}

    @app.post("/api/projects/{project}/queues")
    def project_queue(project: str, payload: dict):
        path = payload.get("path")
        queue = payload.get("queue")
        if not path and isinstance(queue, str) and queue:
            path = str(monitor.queue_path(queue, None))
        if not isinstance(path, str) or not path.strip():
            raise WorkspaceError("请填写 Runner 队列目录")
        store.link_queue(project, path, payload.get("source", ""))
        monitor.tick()
        return {"linked": True}

    def browser_scope(project, queue):
        product = store.project(project)["product"]
        path = monitor.queue_path(queue, project) if queue else None
        occupied = {task.get("target_id") or "serial" for batch in monitor.groups.get(None, [])
                    if batch["project"] == product
                    for task in batch["tasks"] if task["status"] == "running"}
        return path, product, occupied

    def browser_binding_scope(project, queue):
        """已完成或已归档的批次只供回看，新连接归当前项目。"""
        path, product, occupied = browser_scope(project, queue)
        if path:
            tasks = read_object(path / "queue.json").get("tasks") or {}
            if tasks and all(
                task.get("status") == "completed"
                or (task.get("attempt_archive") and task.get("status") != "running")
                for task in tasks.values()
            ) and not launcher.activity(path)[0]:
                path = None
        return path, product, occupied

    def browser_selection_scope(project, path, product, target_url):
        """未执行的测试集批次按输入地址选标签，已有执行记录继续使用原绑定。"""
        state = read_object(path / "queue.json") if path else {}
        original = queue_environment(state)
        defaults = store.browser_tabs(project)
        can_follow = test_set.can_follow_target(project, path, state)
        if target_url:
            selected = browser_target_environment(
                product, target_url, original, defaults.get("environment"),
            )
            if path and not can_follow and selected.rstrip("/") != original.rstrip("/"):
                raise WorkspaceError("本批已有固定执行目标，请选择原站点的标签。", 409)
            if not path or test_set.pending_target(project, path, state, environment=selected):
                return None, selected, state
        elif selected := test_set.pending_target(project, path, state):
            return None, selected, state
        return path, None, state

    @app.get("/api/projects/{project}/browser")
    def project_browser(project: str, queue: str | None = None, choose: bool = False,
                        environment: str | None = None, target_url: str | None = None):
        path, product, occupied = browser_binding_scope(project, queue)
        scope, selected, state = browser_selection_scope(project, path, product, target_url)
        environment = selected or environment
        result = browser_board(product, scope, occupied, choose=choose,
                               defaults=store.browser_tabs(project, environment), environment=environment)
        result["project_scope"] = path is None
        if queue and path is None:
            result["target_url"] = target_url or result.get("environment")
        if path and selected:
            result["target_url"] = target_url or selected
            if choose:
                preview, _ = test_set.target_preview(project, path, product, state, environment=selected)
                result["execution"] = preview
        return result

    @app.post("/api/projects/{project}/browser/connect")
    def connect_browser(project: str, payload: dict, queue: str | None = None):
        path, product, occupied = browser_binding_scope(project, queue)
        scope, environment, _ = browser_selection_scope(project, path, product, payload.get("target_url"))
        return launcher.connect(scope, product, reconnect=payload.get("reconnect") is True,
                                occupied=occupied, environment=environment or store.browser_tabs(project).get("environment"))

    @app.post("/api/projects/{project}/browser/tabs")
    def bind_browser_tabs(project: str, payload: dict, queue: str | None = None):
        path, product, occupied = browser_binding_scope(project, queue)
        with launcher.lock:
            scope, environment, state = browser_selection_scope(project, path, product, payload.get("target_url"))
            confirmation = payload.get("confirmation")
            token = None
            if confirmation is not None:
                preview, _ = test_set.target_preview(project, path, product, state, environment=environment)
                if (
                    not preview or not isinstance(confirmation, dict)
                    or confirmation.get("confirmed") is not True
                    or confirmation.get("plan_hash") != preview["plan_hash"]
                ):
                    raise WorkspaceError("标签或路线已变化，请重新核对执行范围。", 409)
                token = preview["plan_hash"]
            result = launcher.bind_tabs(
                scope, product, payload.get("tabs"), occupied, project=project, environment=environment,
            )
            if test_set.manages_batch(project, path):
                if scope:
                    store.save_browser_tabs(project, queue_environment(state), result["bound"])
                if token or environment:
                    result["ready_to_run"] = test_set.follow_target(
                        project, path, product, confirmation=token,
                    )
            return result

    @app.post("/api/projects/{project}/browser/open-tab")
    def open_browser_tab(project: str, payload: dict, queue: str | None = None):
        """按空闲数量后台打开目标 URL，并自动绑定新标签。"""
        path, product, occupied = browser_binding_scope(project, queue)
        with launcher.lock:
            if queue and path is None:
                browser_target_environment(product, payload.get("url"), store.browser_tabs(project).get("environment"))
            result = launcher.open_and_bind_tab(path, product, project, payload.get("url"), occupied)
            if result.get("bound") and test_set.manages_batch(project, path):
                state = read_object(path / "queue.json")
                if not result.get("follow_project"):
                    store.save_browser_tabs(project, queue_environment(state), result["bound"])
                elif test_set.pending_target(project, path, state):
                    result["follow_project"] = False
            return result

    @app.post("/api/projects/{project}/browser/switch-tab")
    def switch_project_tab(project: str, payload: dict, queue: str | None = None):
        path, product, _ = browser_binding_scope(project, queue)
        scope, environment, _ = browser_selection_scope(project, path, product, None)
        return switch_browser_tab(
            product, scope, payload.get("target"), defaults=store.browser_tabs(project, environment),
        )

    @app.get("/api/projects/{project}/queues/{queue}/dispatch")
    def dispatch_status(project: str, queue: str, known: str = ""):
        path = monitor.queue_path(queue, project)
        product = store.project(project)["product"]
        result = launcher.routes(path, product, known)
        result["pending_target"] = test_set.pending_target(project, path, read_object(path / "queue.json"))
        return result

    @app.get("/api/projects/{project}/queues/{queue}/target")
    def preview_queue_target(project: str, queue: str):
        path, product, _ = browser_scope(project, queue)
        preview, _ = test_set.target_preview(project, path, product, read_object(path / "queue.json"))
        return preview

    @app.post("/api/projects/{project}/queues/{queue}/target")
    def confirm_queue_target(project: str, queue: str, payload: dict):
        path, product, _ = browser_scope(project, queue)
        token = payload.get("plan_hash")
        if payload.get("confirmed") is not True or not isinstance(token, str):
            raise WorkspaceError("请先确认本批的地址和写入范围", 409)
        test_set.follow_target(project, path, product, confirmation=token)
        return {"accepted": True}

    @app.get("/api/projects/{project}/queues/{queue}/case-results")
    def preview_batch_case_results(project: str, queue: str):
        """回读当前项目所选批次的逐例结果。"""
        return read_case_results(project, queue)

    @app.post("/api/projects/{project}/queues/{queue}/case-results")
    def save_batch_case_results(project: str, queue: str, payload: dict):
        """确认预览后只更新勾选用例的本地执行结果。"""
        return case_results.apply(store, project, read_case_results(project, queue), payload)

    @app.post("/api/projects/{project}/queues/{queue}/tasks/{task}/pause")
    def task_pause(project: str, queue: str, task: str, payload: dict):
        from runner_core.engine import Blocked
        from runner_core.task_queue import TaskQueue

        paused = payload.get("paused")
        if type(paused) is not bool:
            raise WorkspaceError("请选择暂停或恢复任务")
        path = monitor.queue_path(queue, project)
        try:
            control = TaskQueue(path, project_id=store.project(project)["product"])
            status = control.set_task_pause(task, paused)
        except Blocked as error:
            raise WorkspaceError("任务状态已变化，请刷新后重试", 409) from error
        monitor.tick()
        return {"status": status}

    @app.put("/api/projects/{project}/queues/{queue}/dispatch")
    def dispatch_mode(project: str, queue: str, payload: dict):
        return launcher.mode(monitor.queue_path(queue, project), store.project(project)["product"],
                             payload.get("automatic"), expected_version=payload.get("version"))

    @app.post("/api/projects/{project}/queues/{queue}/run")
    def queue_run(project: str, queue: str, payload: dict):
        path, product, occupied = browser_scope(project, queue)
        if not test_set.follow_target(project, path, product):
            raise WorkspaceError("请先确认在当前已连接的站点执行本批路线", 409)
        return launcher.launch(
            path, product, armed=payload.get("confirmed"), project=project, occupied=occupied,
            route=payload.get("route"), expected_version=payload.get("version"),
        )

    @app.get("/api/projects/{project}/bugs/{bug}")
    def read_bug(project: str, bug: str):
        return store.bug(project, bug)

    @app.post("/api/projects/{project}/bugs", status_code=201)
    def create_bug(project: str, payload: dict):
        """创建项目内的本机草稿。"""
        title = required_text(payload.get("title"), "标题", 250).strip()
        if "\n" in title or "\r" in title:
            raise WorkspaceError("标题请写在一行内")
        body = payload.get("body")
        if body is not None:
            body = required_text(body, "正文", 200000)
        return store.new_bug(project, title=title, body=body)

    @app.get("/api/projects/{project}/bug-notes/{number}")
    def get_bug_note(project: str, number: int):
        with store.connection() as db:
            return {"note": store.read_bug_note(db, project, number)}

    @app.put("/api/projects/{project}/bug-notes/{number}")
    def save_bug_note(project: str, number: int, payload: dict):
        return store.save_bug_note(project, number, payload.get("note"), payload.get("previous"))

    @app.put("/api/projects/{project}/bug-recycle")
    def set_bug_recycle(project: str, payload: dict):
        """更新本机回收站，不调用 Gitee。"""
        return store.set_bug_recycle(project, payload.get("numbers"), payload.get("recycled"))

    @app.get("/api/projects/{project}/bugs/{bug}/original")
    def original_bug(project: str, bug: str):
        """按需只读展示此问题在已关联结果目录中的技术原稿。"""
        location = store.bug(project, bug)["diagnostics"].get("record_path")
        if not location:
            raise WorkspaceError("这条 Bug 没有关联技术原稿", 404)
        original = Path(location).resolve()
        if original.suffix != ".md" or not any(
            source["project"] == project and original.is_relative_to(source["path"])
            for source in store.sources()
        ):
            raise WorkspaceError("原稿已离开当前项目的结果目录", 404)
        try:
            return {"body": original.read_text(encoding="utf-8")}
        except (OSError, UnicodeError) as error:
            raise WorkspaceError("无法读取技术原稿，请检查原稿位置", 404) from error

    @app.put("/api/projects/{project}/bugs/{bug}")
    def save_bug(project: str, bug: str, payload: dict):
        return store.save_bug(
            project,
            bug,
            payload.get("revision"),
            payload,
            reference_version=payload.get("reference_version"),
        )

    @app.put("/api/projects/{project}/bugs/{bug}/adoption")
    def update_adoption(project: str, bug: str, payload: dict):
        """保存草稿的本地采纳状态。"""
        return store.set_declined(project, bug, payload.get("declined"))

    @app.put("/api/projects/{project}/bugs/{bug}/needs-review")
    def update_needs_review(project: str, bug: str, payload: dict):
        """保存草稿的本地待核对标记。"""
        return store.set_needs_review(project, bug, payload.get("needs_review"))

    @app.post("/api/projects/{project}/assets", status_code=201)
    async def asset_upload(project: str, request: Request):
        content = bytearray()
        async for chunk in request.stream():
            content.extend(chunk)
            if len(content) > gitee.MAX_BYTES:
                raise WorkspaceError("单张图片最多 25 MiB", 413)
        digest = await asyncio.to_thread(store.save_asset, project, bytes(content))
        return {"sha": digest}

    @app.get("/api/projects/{project}/assets/{digest}")
    def asset_read(project: str, digest: str):
        path, mime = store.asset(project, digest)
        return FileResponse(path, media_type=mime)

    @app.post("/api/projects/{project}/assets/{digest}/mark")
    def mark_asset(project: str, digest: str, payload: dict):
        """保存同项目截图的带框副本，返回可供草稿引用的图片。"""
        path, _ = store.asset(project, digest)
        content = marked_picture(path.read_bytes(), payload.get("regions"))
        return {"sha": store.save_asset(project, content)}

    @app.put("/api/projects/{project}/gitee/parent-link")
    def save_parent_link(project: str, payload: dict):
        return store.save_parent_link(project, payload.get("parentUrl"))

    @app.put("/api/projects/{project}/gitee")
    def gitee_config(project: str, payload: dict):
        return remote.bind(project, payload)

    @app.post("/api/projects/{project}/gitee/resolve")
    def gitee_resolve(project: str, payload: dict):
        return remote.resolve_target(project, payload)

    @app.get("/api/projects/{project}/gitee/members")
    def gitee_members(project: str):
        return remote.members(project)

    @app.post("/api/projects/{project}/gitee/sync")
    def gitee_sync(project: str):
        return remote.sync_with_report(project)

    @app.post("/api/projects/{project}/gitee/details")
    def gitee_details(project: str):
        return remote.refresh_details(project)

    @app.post("/api/projects/{project}/gitee/issues/{issue}/refresh")
    def gitee_issue(project: str, issue: int):
        return remote.get_issue(project, issue)

    @app.get("/api/projects/{project}/gitee/issues/{issue}")
    def cached_gitee_issue(project: str, issue: int):
        """读取一条已绑定 Gitee Bug 的本机缓存。"""
        return store.issue(project, issue)

    @app.get("/api/projects/{project}/gitee/issues/{issue}/states")
    def gitee_issue_states(project: str, issue: int):
        return remote.issue_states(project, issue)

    @app.put("/api/projects/{project}/gitee/issues/{issue}/description-draft")
    def save_gitee_description_draft(project: str, issue: int, payload: dict):
        """保存已提交 Bug 的本地描述草稿。"""
        return store.save_issue_description(
            project, issue, payload.get("base_body"), payload.get("body"), payload.get("revision")
        )

    @app.put("/api/projects/{project}/gitee/issues/{issue}/state-draft")
    def save_gitee_state_draft(project: str, issue: int, payload: dict):
        """仅在本机保存这条 Bug 的目标状态。"""
        return store.save_issue_state(
            project,
            issue,
            gitee.positive(payload.get("base_state_id"), "原状态 ID"),
            {
                "id": gitee.positive(payload.get("state_id"), "目标状态 ID"),
                "label": required_text(payload.get("label"), "目标状态", 100),
            },
            payload.get("revision"),
        )

    def push_saved_issue(project, issue, payload, *, saved_only=False, assignment=None):
        current = store.issue(project, issue)
        draft = (
            None if payload.get("include_description") is False else current["description_draft"]
        )
        state_revision = payload.get("state_revision")
        state = None
        if state_revision is not None:
            state = current["state_draft"]
            if not state or state["revision"] != state_revision:
                raise WorkspaceError("待推送状态已变化，请核对当前保存版本", 409)
        state_id = (
            state["state"]["id"] if state else None if saved_only else payload.get("state_id")
        )
        base_id = state["base"] if state else payload.get("base_state_id")
        revision_matches = (draft or {}).get("revision") == payload.get("revision")
        if (not draft and state_id is None) or not revision_matches:
            raise WorkspaceError("待推送草稿已变化，请核对当前保存版本", 409)
        return remote.push_issue_changes(
            project,
            issue,
            draft,
            state_id=state_id,
            base_state_id=base_id,
            state_revision=state_revision,
            assignment=assignment,
        )

    @app.post("/api/projects/{project}/gitee/issues/{issue}/push")
    def push_gitee_issue(project: str, issue: int, payload: dict):
        """由工作台推送按钮确认更新指定 Bug 的描述和状态。"""
        if payload.get("confirmed") is not True:
            raise WorkspaceError("请点击“推送”确认更新 Gitee 描述或状态")
        return push_saved_issue(project, issue, payload)

    @app.post("/api/projects/{project}/gitee/push-selected")
    def push_selected_gitee_issues(project: str, payload: dict):
        """逐条推送明确勾选的保存版本，并返回各条的回读结果。"""
        if payload.get("confirmed") is not True:
            raise WorkspaceError("请点击“推送所选”确认更新 Gitee")
        entries = payload.get("issues")
        if (
            not isinstance(entries, list)
            or not entries
            or any(
                not isinstance(item, dict) or type(item.get("id")) is not int or item["id"] < 1
                for item in entries
            )
        ):
            raise WorkspaceError("请选择要推送的 Bug")
        if len({item["id"] for item in entries}) != len(entries):
            raise WorkspaceError("同一个 Bug 只能选择一次")
        assignment = bug_assignment(payload.get("assignment"), required=True)
        if assignment["assignee"] != "none" and assignment["assignee"] not in {
            member["id"] for member in remote.members(project)
        }:
            raise WorkspaceError("负责人已不在当前项目，请重新选择")
        updated, failed = [], []
        for item in entries:
            try:
                updated.append(push_saved_issue(project, item["id"], item, saved_only=True, assignment=assignment))
            except (WorkspaceError, gitee.BugError) as error:
                message = (
                    str(error) if isinstance(error, WorkspaceError) else remote.error_message(error)
                )
                failed.append({"id": item["id"], "error": message})
        return {"updated": updated, "failed": failed}

    @app.post("/api/projects/{project}/gitee/issues/{issue}/cancel")
    def cancel_gitee_issue(project: str, issue: int, payload: dict):
        """收到用户确认后，取消这条已提交的 Bug。"""
        if payload.get("confirmed") is not True:
            raise WorkspaceError("请先确认要取消的 Gitee Bug")
        return remote.cancel_issue(project, issue, base_state_id=payload.get("base_state_id"))

    @app.put("/api/projects/{project}/gitee/issues/{issue}/tracking")
    def gitee_tracking(project: str, issue: int, payload: dict):
        store.track(project, issue, payload.get("state", ""), payload.get("owner", ""))
        return {"saved": True}

    @app.post("/api/projects/{project}/bugs/{bug}/prepare")
    def prepare(project: str, bug: str, payload: dict):
        return remote.preview(
            project,
            bug,
            payload.get("revision"),
            assignment=payload.get("assignment"),
            reference_version=payload.get("reference_version"),
            submission_state=payload.get("submission_state"),
        )

    @app.post("/api/projects/{project}/bugs/{bug}/submit")
    def submit(project: str, bug: str, payload: dict):
        if payload.get("confirmed") is not True:
            raise WorkspaceError("请先核对已保存稿和实际目标，再点击确认提交")
        return remote.submit(
            project,
            bug,
            payload.get("revision"),
            payload.get("confirmation"),
            assignment=payload.get("assignment"),
            submission_state=payload.get("submission_state"),
            approval_source="用户在本机工作台确认创建 Bug、上传所列图片及应用选定提交状态",
        )

    @app.post("/api/projects/{project}/bugs/{bug}/reconcile")
    def reconcile(project: str, bug: str):
        return remote.reconcile(project, bug)

    return app
