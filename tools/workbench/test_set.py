"""保存已准备的测试路线，用户点入队后才交给 Runner 调度。"""

import hashlib
import json
import logging
import os
import re
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from dashboard_data import task_flow
from queue_status import read_object
from runner_core.engine import Blocked, atomic_json, digest
from runner_core.input_preparation import materialize_spec
from runner_core.local_config import current_runtime_path
from runner_core.operation_ledger import operation_counts
from runner_core.parallel_queue import verify_parallel_releases
from runner_core.projects import load_project
from runner_core.queue_integrity import eligibility, seal_payload, verify_payload
from runner_core.release_compiler import compile_pinned_plan as compile_plan
from runner_core.runtime_repair import upgrade_public_entry
from runner_core.task_queue import TaskQueue

from .dispatch import Launcher, browser_board, idle_batch, matching_page, queue_environment
from .store import WorkspaceError, dump, required_text

BATCH_SOURCE = "工作台测试集"
CHINA = timezone(timedelta(hours=8))
REPEAT_TASK_PREFIX = "set-run-"
LATEST_RUN = (
    "SELECT task_id,batch,prepared,state FROM test_set_runs "
    "WHERE test_id=? AND state<>'cancelled' ORDER BY rowid DESC LIMIT 1"
)


def enqueue_prepared(queue, key, prepared, *, request_dispatch=False):
    """走 Runner 原有计划、授权和冻结版本校验。"""
    try:
        queue.enqueue(
            key,
            prepared["spec"],
            prepared["release"],
            prepared["authorization"],
            request_dispatch=request_dispatch,
        )
    except (Blocked, OSError, ValueError, TypeError, KeyError) as error:
        reason = str(error).split(":", 1)[0]
        hint = f"（{reason}）" if re.fullmatch(r"[A-Z][A-Z0-9_]{1,80}", reason) else ""
        raise WorkspaceError(f"测试路线未能入队，请核对计划、授权和冻结版本{hint}") from error


class TestSet:
    """保存可复用路线，并为每次入队保留独立的任务记录。"""

    def __init__(self, store, launcher=None):
        self.store = store
        self.launcher = launcher or Launcher(store)
        self.root = store.directory / "test-set-queues"

    def list(self, project):
        """显示保留的路线、历史执行次数和当前入队状态。"""
        with self.store.connection() as db:
            product = self.store.project_row(db, project)["product"]
            routes = db.execute(
                "SELECT id,title,prepared FROM test_set WHERE project=? ORDER BY rowid",
                (project,),
            ).fetchall()
            runs = db.execute(
                "SELECT r.test_id,r.task_id,r.batch,r.state FROM test_set_runs r "
                "JOIN test_set t ON t.id=r.test_id WHERE t.project=? AND r.state<>'cancelled' "
                "ORDER BY r.rowid",
                (project,),
            ).fetchall()

            counts = Counter()
            latest = {}
            batches = {}
            for run in runs:
                path = run["batch"]
                if path not in batches:
                    batches[path] = read_object(Path(path) / "queue.json").get("tasks", {})
                task = batches[path].get(run["task_id"], {})
                if task.get("claimed_at") or task.get("status") in {"running", "completed"}:
                    counts[run["test_id"]] += 1
                latest[run["test_id"]] = (run, task)

            items = []
            for row in routes:
                key = row["id"]
                item = {"id": key, "title": row["title"], "execution_count": counts[key]}
                if key in latest:
                    run, task = latest[key]
                    if self.finished_run(task):
                        item["last_task"] = run["task_id"]
                    elif run["state"] == "queued" or task:
                        blocked = not task or task.get("status") == "blocked"
                        if run["task_id"] != key:
                            item["queue_task"] = run["task_id"]
                        items.append({
                            **item,
                            "queue_status": "blocked" if blocked else task["status"],
                            "can_cancel": bool(task and TaskQueue.can_cancel_pending(task)),
                        })
                        continue
                if item.get("last_task"):
                    items.append(item)
                    continue
                prepared = json.loads(row["prepared"])
                if "spec" not in prepared:
                    item["pending_binding"] = True
                else:
                    try:
                        prepared = self.for_connected_environment(project, product, prepared)
                        if self.needs_confirmation(product, prepared):
                            item["approval"] = prepared["approval"]
                    except WorkspaceError as error:
                        item["target_error"] = str(error)
                items.append(item)
            return items

    @staticmethod
    def finished_run(task):
        """完成或明确归档的记录可复跑，阻塞中的原任务继续保留。"""
        return task.get("status") == "completed" or bool(task.get("attempt_archive"))

    def preview(self, project, key):
        """展开保存的冻结计划，已入队时读取队列里的版本。"""
        with self.store.connection() as db:
            product = self.store.project_row(db, project)["product"]
            row = db.execute(
                "SELECT prepared FROM test_set WHERE project=? AND id=?", (project, key)
            ).fetchone()
            attempt = db.execute(LATEST_RUN, (key,)).fetchone()
        if row is None:
            raise WorkspaceError("找不到待入队的测试条目", 404)
        prepared = json.loads(row["prepared"])
        if attempt:
            task = read_object(Path(attempt["batch"]) / "queue.json").get("tasks", {}).get(
                attempt["task_id"]
            )
            if task and not self.finished_run(task):
                prepared.update(spec=task["spec"], release=task["release"])
            else:
                task = None
        else:
            task = None
        spec = prepared.get("spec")
        if spec is None:
            return prepared["design"]
        if task is None:
            try:
                prepared = self.for_connected_environment(project, product, prepared)
            except WorkspaceError:
                # 目标站不可运行时仍允许查看原设计，列表会显示具体原因。
                pass
        try:
            plan = compile_plan(prepared["spec"], prepared["release"])
        except (Blocked, OSError, ValueError, KeyError) as error:
            raise WorkspaceError("路线无法展开，请核对保存的计划和冻结版本", 409) from error
        flow = task_flow(product, plan, {}, prepared["spec"], "ready")
        return {
            **prepared.get("design", {}),
            "steps": [step["title"] for step in flow["steps"]],
        }

    def for_connected_environment(self, project, product, prepared, *, environment=None):
        """用本次连接生成执行计划，保存的路线只提供步骤和入口参考。"""
        environment = environment or self.store.browser_tabs(project).get("environment")
        spec = prepared["spec"]
        original = spec["environment"]
        if not environment or environment.rstrip("/") == original.rstrip("/"):
            return self.prefer_entry_release(load_project(product), prepared)
        if sample := prepared.get("target_samples", {}).get(environment.rstrip("/")):
            try:
                ready = self.prepare_for_confirmation(
                    product, spec["title"], {**sample["spec"], "environment": environment},
                    sample["release"],
                )
            except (Blocked, OSError, ValueError, KeyError) as error:
                raise WorkspaceError("目标站样本无法运行，请核对保存的计划和冻结版本。", 409) from error
            return {**prepared, **ready, "target_changed": True}

        route = urlsplit(spec["start_url"])
        source = urlsplit(original)
        root = source.path.rstrip("/")
        target = {"eligible": True, "target_id": "route", "url": spec["start_url"]}
        if spec.get("initial_bindings") or spec.get("baseline_ref") or not matching_page(target, original):
            raise WorkspaceError("请为当前站点提供这条路线需要的业务样本。", 409)
        entry = route.path[len(root):]
        start = environment.rstrip("/") + (entry or "/")
        project_config = load_project(product)
        if not project_config.accepts_url(start):
            raise WorkspaceError("已连接的站点不属于该产品。", 409)
        hook = getattr(project_config.adapter, "retarget_test_set", None)
        release = prepared["release"]
        source_plan = None
        target_spec = None
        if not (route.query or route.fragment):
            if not spec.get("initial_identity") and entry.strip("/") in {"", "dashboard"}:
                target_spec = spec
            elif hook:
                try:
                    source_plan = compile_plan(spec, release)
                except (Blocked, OSError, ValueError, KeyError) as error:
                    raise WorkspaceError("原路线无法编译，请核对保存的计划和冻结版本。", 409) from error
                target_spec = hook(spec, start, source_plan["steps"])
        if target_spec is None:
            raise WorkspaceError("请核对当前站点的路线入口和业务样本。", 409)
        target_spec = {**target_spec, "environment": environment, "start_url": start}
        try:
            ready = self.prepare_for_confirmation(product, spec["title"], target_spec, release)
        except (Blocked, OSError, ValueError, KeyError):
            pointer = read_object(current_runtime_path(project_config.workspace, product))
            if pointer.get("project_id") != product or not pointer.get("release"):
                raise WorkspaceError("当前冻结版本不支持这个站点的路线，请配置支持该站点的 Action 版本。", 409) from None
            try:
                source_plan = source_plan or compile_plan(spec, release)
                target_spec["execution_policy"] = source_plan.get("execution_policy")
                target_spec["action_version"] = pointer["version"]
                ready = self.prepare_for_confirmation(
                    product, spec["title"], target_spec, pointer["release"],
                )
            except (Blocked, OSError, ValueError, KeyError) as error:
                raise WorkspaceError("当前 Action 版本无法在此站点运行这条路线，请核对入口和步骤。", 409) from error
        return self.prefer_entry_release(project_config, {**prepared, **ready, "target_changed": True})

    @staticmethod
    def prefer_entry_release(project, prepared):
        """沿用路线原语义，只在当前版本补齐了公开入口时采用它。"""
        spec = prepared["spec"]
        public_entry = getattr(project.adapter, "public_entry_page", None)
        if not public_entry or not public_entry(spec):
            return prepared
        pointer = read_object(current_runtime_path(project.workspace, project.id))
        release = pointer.get("release")
        if pointer.get("project_id") != project.id or not release or release == prepared["release"]:
            return prepared
        try:
            upgraded = upgrade_public_entry(spec, prepared["release"], release, pointer["version"])
        except (Blocked, OSError, ValueError, KeyError):
            return prepared
        if not upgraded:
            return prepared
        upgraded_spec, plan = upgraded
        updated = {**prepared, "spec": upgraded_spec, "release": release}
        if prepared.get("approval"):
            updated["approval"] = {**prepared["approval"], "plan_hash": digest(plan)}
        return updated

    def upgrade_unclaimed_entries(self, path, product, state):
        """旧队列未领取的任务在下一次调度前采用兼容的入口版本。"""
        project = load_project(product)
        updates = {}
        for key, task in state.get("tasks", {}).items():
            if (
                task["status"] != "ready" or task.get("claimed_at")
                or task.get("browser_assignment") or task.get("baseline_ref")
                or not verify_payload(task) or (path / "runs" / key).exists()
            ):
                continue
            updated = self.prefer_entry_release(project, task)
            if updated is not task:
                updates[key] = updated
        if not updates:
            return
        with idle_batch(path):
            with TaskQueue(path, project_id=product).locked() as current:
                for key, upgraded in updates.items():
                    task = current["tasks"].get(key)
                    if task != state["tasks"][key] or (path / "runs" / key).exists():
                        continue
                    task.setdefault("entry_release_history", []).append({
                        "previous_release": task["release"],
                        "new_release": upgraded["release"],
                        "at": datetime.now(timezone.utc).isoformat(),
                    })
                    task.update(spec=upgraded["spec"], release=upgraded["release"])
                    task["version"] += 1
                    seal_payload(task)

    @staticmethod
    def needs_confirmation(product, prepared):
        """按目标站策略和跨站写入额度要求本次确认。"""
        approval = prepared.get("approval")
        return bool(approval and (
            load_project(product).requires_environment_authorization(approval["environment"])
            or (prepared.get("target_changed") and any(approval["limits"].values()))
        ))

    def add(self, project, title, spec, release, authorization):
        """通过离线入队校验取得规范化计划，正式入队由使用者触发。"""
        product = self.store.project(project)["product"]
        title = required_text(title, "测试标题", 150).strip()
        key = "set-" + uuid.uuid4().hex[:20]
        prepared = self.prepare(product, key, title, self.prepare_route(product, spec), release, authorization)
        with self.store.connection(write=True) as db:
            db.execute(
                "INSERT INTO test_set(id,project,title,prepared) VALUES(?,?,?,?)",
                (key, project, title, dump(prepared)),
            )
        return {"id": key, "title": title}

    @staticmethod
    def prepare_route(product, spec):
        """由产品适配器校正新测试路线的正常页面分支。"""
        hook = getattr(load_project(product).adapter, "prepare_test_set", None)
        return hook(spec) if hook and isinstance(spec, dict) else spec

    def prepare(self, product, key, title, spec, release, authorization):
        """在临时目录检验冻结版本、计划和授权，返回与入队一致的资料。"""
        if not isinstance(spec, dict) or not isinstance(authorization, dict):
            raise WorkspaceError("请提供测试计划和对应的授权 JSON")
        prepared = {
            "spec": {**spec, "title": title, "display_name": title},
            "release": str(Path(release).resolve()),
            "authorization": authorization,
        }
        with TemporaryDirectory(prefix="prepare-test-", dir=self.store.directory) as folder:
            queue = TaskQueue(folder, project_id=product)
            enqueue_prepared(queue, key, prepared)
            task = read_object(queue.path)["tasks"][key]
            prepared["spec"] = task["spec"]
        return prepared

    def prepare_for_confirmation(self, product, title, spec, release):
        """编译指定站点的路线和操作额度，等待用户确认入队。"""
        project = load_project(product)
        release = Path(release).resolve()
        registry = read_object(release / "actions.json")
        spec = materialize_spec(
            {**spec, "title": title, "display_name": title}, project=project,
            force=registry.get("input_preparation_contract_version") == 1,
        )
        plan = compile_plan(spec, release)
        if plan["project_id"] != product:
            raise WorkspaceError("路线与当前项目不一致")
        return {"spec": spec, "release": str(release), "approval": {
            "environment": plan["environment"], "start_url": plan["start_url"],
            "plan_hash": digest(plan), "limits": operation_counts(plan),
        }}

    def stage(self, project, design):
        """保存完整步骤与预期，等待正式环境及执行授权。"""
        self.store.project(project)
        if not isinstance(design, dict):
            raise WorkspaceError("请提供路线设计")
        title = required_text(design.get("title"), "测试标题", 150).strip()
        preview = {}
        for field, label in (("steps", "操作步骤"), ("expected", "预期结果")):
            lines = design.get(field)
            if not isinstance(lines, list) or not lines:
                raise WorkspaceError(f"请填写{label}")
            preview[field] = [required_text(line, label, 2000) for line in lines]
        preview["evidence"] = required_text(design.get("evidence"), "取证说明", 1000)
        key = "set-" + uuid.uuid4().hex[:20]
        with self.store.connection(write=True) as db:
            db.execute(
                "INSERT INTO test_set(id,project,title,prepared) VALUES(?,?,?,?)",
                (key, project, title, dump({"design": preview})),
            )
        return {"id": key, "title": title, "pending_binding": True}

    def bind(self, project, key, spec, release, authorization):
        """绑定已核对环境的可执行路线，沿用测试集原条目。"""
        product = self.store.project(project)["product"]
        with self.store.connection() as db:
            row = db.execute(
                "SELECT title,prepared FROM test_set WHERE project=? AND id=? AND queued=0",
                (project, key),
            ).fetchone()
        pending = json.loads(row["prepared"]) if row else {}
        if "design" not in pending:
            raise WorkspaceError("找不到待绑定的测试路线", 404)
        if "spec" in pending:
            raise WorkspaceError("此测试路线已绑定", 409)
        spec = self.prepare_route(product, spec)
        ready = (
            self.prepare_for_confirmation(product, row["title"], spec, release)
            if authorization is None
            else self.prepare(product, key, row["title"], spec, release, authorization)
        )
        ready["design"] = pending["design"]
        with self.store.connection(write=True) as db:
            result = db.execute(
                "UPDATE test_set SET prepared=? WHERE project=? AND id=? AND prepared=? AND queued=0",
                (dump(ready), project, key, row["prepared"]),
            )
            if result.rowcount != 1:
                raise WorkspaceError("此测试路线已更新，请重新读取", 409)
        return {"id": key, "title": row["title"]}

    def bind_target_sample(self, project, key, spec, release):
        """为同一组步骤保存目标站点的样本，执行时按实际目标重新确认。"""
        with self.store.connection(write=True) as db:
            product = self.store.project_row(db, project)["product"]
            row = db.execute(
                "SELECT title,prepared FROM test_set WHERE project=? AND id=?", (project, key),
            ).fetchone()
            prepared = json.loads(row["prepared"]) if row else {}
            if "spec" not in prepared:
                raise WorkspaceError("请先保存可执行路线", 409)
            original = prepared["spec"]
            environment = (spec.get("environment") or "").rstrip("/")
            target = {"eligible": True, "target_id": "sample", "url": spec.get("start_url")}
            if (
                environment == original["environment"].rstrip("/")
                or not load_project(product).accepts_url(environment)
                or not matching_page(target, environment)
            ):
                raise WorkspaceError("请提供另一个产品站点及该站点的样本入口")
            if spec.get("actions") != original["actions"] or original.get("baseline_ref"):
                raise WorkspaceError("目标站样本须沿用同一条路线的操作步骤")
            sample = dict(original)
            for field in ("environment", "start_url", "action_version", "inputs",
                          "initial_identity", "initial_bindings"):
                sample.pop(field, None)
                if field in spec:
                    sample[field] = spec[field]
            try:
                source_plan = compile_plan(original, prepared["release"])
                sample["execution_policy"] = source_plan.get("execution_policy")
                ready = self.prepare_for_confirmation(product, row["title"], sample, release)
            except (Blocked, OSError, ValueError, KeyError) as error:
                raise WorkspaceError("目标站样本无法运行，请核对入口、数据和 Action 版本", 409) from error
            prepared.setdefault("target_samples", {})[environment] = {
                field: ready[field] for field in ("spec", "release")
            }
            db.execute("UPDATE test_set SET prepared=? WHERE id=?", (dump(prepared), key))
        return {"id": key, "title": row["title"], "environment": environment}

    def batches(self, project=None):
        """已关联的测试集执行批次，其他批次仍由各自的调度方式管理。"""
        return [
            row
            for row in self.store.batches(project)
            if row["source"] == BATCH_SOURCE and Path(row["path"]).is_relative_to(self.root)
        ]

    def destination(self, project, environment):
        """优先复用同环境仍有待办的批次，其他任务进入当天的批次。"""
        for row in reversed(self.batches(project)):
            path = Path(row["path"])
            state = read_object(path / "queue.json")
            if self.accepts_tasks(path, state, environment) and any(
                task["status"] in {"ready", "running"} for task in state.get("tasks", {}).values()
            ):
                return path
        day = datetime.now(CHINA).date().isoformat()
        tag = hashlib.sha256(environment.encode()).hexdigest()[:12]
        path = self.root / project / f"{day}-{tag}"
        if (path / "queue.json").exists() and not self.accepts_tasks(
            path, read_object(path / "queue.json"), environment
        ):
            return path.with_name(f"{path.name}-{uuid.uuid4().hex[:8]}")
        return path

    @staticmethod
    def accepts_tasks(path, state, environment):
        """封存或停在全局卡点的批次保留原状，新任务另选批次。"""
        return (
            queue_environment(state) in {"", environment}
            and not state.get("sealed")
            and not state.get("blocking_item")
            and not (path / "STOP").exists()
        )

    def authorize_for_enqueue(self, product, key, prepared, confirmation, *, require_confirmation=False):
        """把一次目标确认保存为与该计划和路线绑定的本地许可。"""
        approval = prepared["approval"]
        needs_confirmation = require_confirmation or self.needs_confirmation(product, prepared)
        if (needs_confirmation or confirmation is not None) and (
            not isinstance(confirmation, dict)
            or confirmation.get("confirmed") is not True
            or confirmation.get("plan_hash") != approval["plan_hash"]
        ):
            raise WorkspaceError("请核对并确认这条路线的执行地址和写入范围", 409)
        plan = compile_plan(prepared["spec"], prepared["release"])
        if digest(plan) != approval["plan_hash"]:
            raise WorkspaceError("路线已变化，请重新核对执行地址", 409)
        limits = approval["limits"]
        grant = self.store.directory / "test-set-approvals" / key / "grant.json"
        if prepared.get("authorization"):
            grant = grant.parent / approval["plan_hash"] / "grant.json"
        grant.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(grant, {
            "id": key, "project_id": product, "environment": approval["environment"],
            "confirmed": True, "limits": limits, "source": "工作台确认目标和范围后执行",
        })
        return {
            **prepared, "authorization": {
                "project_id": product, "environment": approval["environment"], "confirmed": True,
                **{f"{operation}_limit": limits[operation] for operation in ("create", "ppt", "feedback", "upload")},
                "operation_grant": str(grant),
            },
        }

    def can_follow_target(self, project, path, state):
        """检查测试集批次是否仍处在第一次执行之前。"""
        return (
            self.manages_batch(project, path)
            and bool(state.get("tasks"))
            and not any((path / name).exists() for name in ("queue-heartbeat.json", "runs", "STOP"))
            and all(
                task["status"] == "ready" and not task.get("browser_assignment")
                and not task.get("baseline_ref") and verify_payload(task)
                for task in state["tasks"].values()
            )
        )

    def pending_target(self, project, path, state, *, environment=None):
        """返回未执行批次可以跟随的新环境。"""
        if self.can_follow_target(project, path, state):
            selected = environment or self.store.browser_tabs(project).get("environment")
            if selected and selected.rstrip("/") != queue_environment(state).rstrip("/"):
                return selected
        return None

    def manages_batch(self, project, path):
        """识别由当前项目测试集创建的队列。"""
        return path is not None and path.is_relative_to(self.root / project)

    def target_preview(self, project, path, product, state, *, environment=None):
        """预览本次连接的地址及整批写入额度。"""
        environment = self.pending_target(project, path, state, environment=environment)
        if not environment:
            return None, {}
        with self.store.connection() as db:
            routes = {
                row["task_id"]: json.loads(row["prepared"])
                for row in db.execute(
                    "SELECT r.task_id,t.prepared FROM test_set_runs r "
                    "JOIN test_set t ON t.id=r.test_id WHERE t.project=? AND r.batch=? "
                    "AND r.state<>'cancelled'", (project, str(path)),
                )
            }
        planned = {}
        limits = {}
        for key, task in state["tasks"].items():
            prepared = {field: task[field] for field in ("spec", "release", "authorization")}
            route = routes.get(key, {})
            if samples := route.get("target_samples"):
                original = route["spec"]
                prepared["target_samples"] = {
                    **samples,
                    original["environment"].rstrip("/"): {
                        "spec": original, "release": route["release"],
                    },
                }
            planned[key] = self.for_connected_environment(
                project, product, prepared, environment=environment,
            )
            for operation, count in planned[key]["approval"]["limits"].items():
                limits[operation] = limits.get(operation, 0) + count
        if any(item["spec"]["environment"] != environment for item in planned.values()):
            raise WorkspaceError("浏览器连接已变更，请重新核对目标地址。", 409)
        summary = {
            "environment": environment,
            "previous_environment": queue_environment(state),
            "start_url": next(iter(planned.values()))["spec"]["start_url"],
            "limits": limits,
            "plan_hash": digest({key: item["approval"]["plan_hash"] for key, item in planned.items()}),
            "confirmation_required": any(
                self.needs_confirmation(product, item) for item in planned.values()
            ),
        }
        return summary, planned

    def follow_target(self, project, path, product, *, confirmation=None):
        """第一次派发前切换目标，按整批核对需要确认的额度。"""
        state = read_object(path / "queue.json")
        environment = self.pending_target(project, path, state)
        if not environment:
            if confirmation is not None:
                raise WorkspaceError("连接已变化或批次已开始，请刷新核对。", 409)
            return True
        if confirmation is None and load_project(product).requires_environment_authorization(environment):
            return False
        with self.launcher.lock, idle_batch(path):
            queue = TaskQueue(path, project_id=product)
            with queue.locked() as current:
                summary, plans = self.target_preview(project, path, product, current)
                if not summary:
                    return False
                if summary["confirmation_required"] and confirmation is None:
                    return False
                if confirmation is not None and confirmation != summary["plan_hash"]:
                    raise WorkspaceError("连接或路线已变化，请重新核对执行范围。", 409)
                with TemporaryDirectory(prefix="follow-test-", dir=self.store.directory) as folder:
                    preview_queue = TaskQueue(folder, project_id=product)
                    for key, prepared in plans.items():
                        approved = self.authorize_for_enqueue(
                            product, key, prepared,
                            {"confirmed": True, "plan_hash": prepared["approval"]["plan_hash"]},
                        )
                        enqueue_prepared(preview_queue, key, approved)
                    validated = read_object(preview_queue.path)["tasks"]
                for key, task in current["tasks"].items():
                    updated = validated[key]
                    task.update({field: updated[field] for field in ("spec", "release", "authorization")})
                    task["version"] += 1
                    seal_payload(task)
                current.pop("parallel", None)
                current.setdefault("target_history", []).append(summary)
        return True

    def enqueue(self, project, key, scope=None, *, confirmation=None, repeat_after=None):
        """同一次操作可安全重试，显式复跑使用新的任务和授权。"""
        if repeat_after is not None and (not isinstance(repeat_after, str) or not repeat_after):
            raise WorkspaceError("请选择要复跑的路线")
        product = self.store.project(project)["product"]
        with self.launcher.lock:
            with self.store.connection(write=True) as db:
                row = db.execute(
                    "SELECT * FROM test_set WHERE project=? AND id=?", (project, key)
                ).fetchone()
                if row is None:
                    raise WorkspaceError("找不到该项目的测试条目", 404)
                prepared = json.loads(row["prepared"])
                if "spec" not in prepared:
                    raise WorkspaceError("请先绑定可执行计划", 409)
                run = db.execute(LATEST_RUN, (key,)).fetchone()
                if repeat_after is not None and run is None:
                    raise WorkspaceError("原执行记录已变化，请刷新测试集", 409)
                if run and repeat_after == run["task_id"]:
                    old = read_object(Path(run["batch"]) / "queue.json").get("tasks", {})
                    if not self.finished_run(old.get(run["task_id"], {})):
                        raise WorkspaceError("原任务还没有结束，请先核对执行状态", 409)
                    run = None
                if run is None:
                    prepared = self.for_connected_environment(project, product, prepared)
                    task_id = key
                    require_confirmation = False
                    if repeat_after is not None:
                        task_id = REPEAT_TASK_PREFIX + uuid.uuid4().hex
                        ready = self.prepare_for_confirmation(
                            product, row["title"], prepared["spec"], prepared["release"]
                        )
                        prepared = {**prepared, **ready}
                        approval = prepared["approval"]
                        require_confirmation = (
                            any(approval["limits"].values())
                            or load_project(product).requires_environment_authorization(
                                approval["environment"]
                            )
                        )
                    if repeat_after is not None and require_confirmation and confirmation is None:
                        return {"approval": prepared["approval"]}
                    if prepared.get("approval"):
                        prepared = self.authorize_for_enqueue(
                            product, task_id, prepared, confirmation,
                            require_confirmation=require_confirmation,
                        )
                    elif confirmation is not None:
                        raise WorkspaceError("当前连接已切换，请重新核对入队目标。", 409)
                    path = self.destination(project, prepared["spec"]["environment"])
                    db.execute(
                        "INSERT INTO test_set_runs(task_id,test_id,batch,prepared,state) "
                        "VALUES(?,?,?,?,'reserved') ON CONFLICT(task_id) DO UPDATE SET "
                        "batch=excluded.batch,prepared=excluded.prepared,state='reserved'",
                        (task_id, key, str(path), dump(prepared)),
                    )
                else:
                    task_id, path = run["task_id"], Path(run["batch"])
                    prepared = json.loads(run["prepared"])
                    if run["state"] == "queued":
                        return self.run_receipt(path, task_id)
                environment = prepared["spec"]["environment"]
            queue = TaskQueue(path, project_id=product)
            state = read_object(queue.path)
            if task_id not in state.get("tasks", {}):
                enqueue_prepared(queue, task_id, prepared, request_dispatch=True)
                with queue.locked() as current:
                    current["idle_policy"] = "pause_when_unrunnable"
                if scope and not state.get("parallel") and not self.launcher.activity(path)[0]:
                    self.copy_bound_targets(queue, scope, environment)
            self.store.link_queue(project, path, BATCH_SOURCE, title="测试集执行")
            with self.store.connection(write=True) as db:
                db.execute(
                    "UPDATE test_set_runs SET state='queued' WHERE task_id=? AND state='reserved'",
                    (task_id,),
                )
        return self.run_receipt(path, task_id)

    @staticmethod
    def run_receipt(path, task_id):
        """返回工作台批次标识与该次运行的任务标识。"""
        return {"queue": hashlib.sha256(os.fsencode(path)).hexdigest()[:24], "task": task_id}

    def cancel(self, project, key, *, task_id=None):
        """撤回尚未执行的路线，保留测试集原条目以便再次入队。"""
        with self.launcher.lock, self.store.connection(write=True) as db:
            product = self.store.project_row(db, project)["product"]
            row = db.execute("SELECT id FROM test_set WHERE project=? AND id=?", (project, key)).fetchone()
            if row is None:
                raise WorkspaceError("找不到该项目的测试条目", 404)
            run = db.execute(LATEST_RUN, (key,)).fetchone()
            if not run:
                return
            if task_id is not None and task_id != run["task_id"]:
                raise WorkspaceError("当前执行记录已变化，请刷新测试集", 409)
            path = Path(run["batch"])
            if not self.manages_batch(project, path):
                raise WorkspaceError("找不到这条路线的所属批次", 409)
            if (path / "queue.json").is_file():
                try:
                    TaskQueue(path, project_id=product).cancel_pending(run["task_id"])
                except Blocked as error:
                    if str(error) == "TASK_HAS_DEPENDENTS":
                        raise WorkspaceError("有其他路线依赖这条路线，暂时无法取消", 409) from error
                    raise WorkspaceError("路线已被领取，请在测试执行中查看或暂停任务", 409) from error
            db.execute("UPDATE test_set_runs SET state='cancelled' WHERE task_id=?", (run["task_id"],))

    @staticmethod
    def copy_bound_targets(queue, scope, environment):
        """继承用户在当前批次绑定的标签；型号不兼容时沿用单标签入口。"""
        source = read_object(scope / "queue.json")
        targets = (source.get("parallel") or {}).get("target_ids", [])
        if not targets or queue_environment(source) != environment:
            return
        try:
            verify_parallel_releases(read_object(queue.path))
            queue.configure_parallel(
                target_ids=targets,
                environment=environment,
                evidence="从当前项目已核对的批次标签继承",
            )
        except (Blocked, OSError, ValueError, KeyError):
            return

    def dispatch(self, discovered):
        """有已绑定空闲标签时启动原调度器，标签或连接未就绪时保留队列。"""
        batches = self.batches()
        if not batches:
            return
        with self.launcher.lock:
            active_products = {
                row["project"] for path, row in discovered if self.launcher.activity(path)[0]
            }
            for batch in batches:
                path = Path(batch["path"])
                state = read_object(path / "queue.json")
                product = state.get("project_id")
                if not product or product in active_products or self.launcher.activity(path)[0]:
                    continue
                child = self.launcher.processes.get(path)
                if child and child.poll() not in {None, 0}:
                    continue
                tasks = state.get("tasks", {})
                control = state.get("dispatch", {})
                candidates = (
                    tasks if control.get("automatic", True) else control.get("requested", [])
                )
                if (path / "STOP").exists() or not any(
                    tasks.get(key, {}).get("status") == "ready"
                    and eligibility(state, key, check_capacity=False) is None
                    for key in candidates
                ):
                    continue
                previous = read_object(path / "queue-heartbeat.json").get("state")
                if previous and previous not in {
                    "stopped:FINISHED",
                    "stopped:IDLE_NO_EXECUTABLE_TASKS",
                    "stopped:PARALLEL_IDLE_NO_READY_TAB",
                }:
                    continue
                try:
                    if not self.follow_target(batch["project"], path, product):
                        continue
                    self.upgrade_unclaimed_entries(path, product, read_object(path / "queue.json"))
                    self.launcher.apply_project_tabs(path, product, batch["project"])
                except WorkspaceError:
                    continue
                board = browser_board(product, path, allow_idle_foreign_pool=True)
                if not board.get("idle"):
                    continue
                try:
                    self.launcher.launch(path, product, armed=True, resume_requested=True)
                except (OSError, WorkspaceError) as error:
                    logging.getLogger(__name__).warning("测试集批次暂未启动：%s", error)
                    continue
                active_products.add(product)
