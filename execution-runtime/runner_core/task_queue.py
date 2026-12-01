"""管理有限批次的完整计划、唯一领取、依赖接续及阻塞恢复。

草稿与 ready 任务隔离，文件锁和原子写防止半写入或重复执行；普通队列等待不调用模型。"""

import argparse
import copy
import fcntl
import json
import os
import re
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import cached_property
from pathlib import Path

from .action_plans import verify_release
from .engine import Blocked, atomic_json, digest
from .release_compiler import compile_pinned_plan as compile_plan


def now():
    """生成统一的 UTC 时间字符串，便于跨进程串联任务和事件。"""
    return datetime.now(timezone.utc).isoformat()


def add_global_block(state, task_id):
    """并行失败分别保留，全局首个未处理问题不能被其他子任务停止结果覆盖。"""
    pending = state.setdefault("blocking_items", [])
    for key in (state.get("blocking_item"), task_id):
        if key and key not in pending:
            pending.append(key)
    state["blocking_item"] = pending[0]


def clear_global_block(state, task_id):
    """只解除已明确处理的那一项，其他未核清的全局失败继续阻止派发。"""
    pending = list(state.get("blocking_items", []))
    current = state.get("blocking_item")
    if current and current not in pending:
        pending.insert(0, current)
    state["blocking_items"] = [key for key in pending if key != task_id]
    state["blocking_item"] = next(iter(state["blocking_items"]), None)


class TaskQueue:
    """单产品有限任务队列；所有写操作通过 locked 事务发布。"""

    def __init__(self, root, *, project_id="example"):
        """绑定本批队列目录与产品，目录中只存该产品的任务状态。"""
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", project_id):
            raise Blocked("INVALID_PROJECT_ID")
        self.project_id = project_id
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "queue.json"
        self._parallel_entries = {}

    @cached_property
    def requires_exact_queue_entry(self):
        """读取产品是否默认要求标签与冻结起始地址一致。"""
        from .projects import load_project

        return getattr(load_project(self.project_id).adapter, "requires_exact_queue_entry", False)

    def configure_policy(self, *, blocking_policy, evidence, child_heartbeat_timeout_s=120):
        """New batches opt in explicitly; historical global stopping is unchanged."""
        if blocking_policy not in {"global", "dependency_isolation"} or not evidence:
            raise Blocked("QUEUE_POLICY_EVIDENCE_REQUIRED")
        if not 5 <= child_heartbeat_timeout_s <= 3600:
            raise Blocked("INVALID_CHILD_HEARTBEAT_DEADLINE")
        with self.locked() as state:
            if any(task["status"] == "running" for task in state["tasks"].values()):
                raise Blocked("CANNOT_CHANGE_ACTIVE_QUEUE_POLICY")
            state["blocking_policy"] = blocking_policy
            state["child_heartbeat_timeout_s"] = child_heartbeat_timeout_s
            state.setdefault("policy_history", []).append(
                {
                    "blocking_policy": blocking_policy,
                    "evidence": evidence,
                    "at": now(),
                }
            )

    def configure_parallel(self, *, target_ids, environment, evidence):
        """为当前队列显式登记一至三个后台标签；不连接浏览器、不创建业务对象。"""
        from urllib.parse import urlsplit

        parsed = urlsplit(environment)
        if (
            not isinstance(target_ids, (list, tuple))
            or not 1 <= len(target_ids) <= 3
            or len(set(target_ids)) != len(target_ids)
            or any(
                not isinstance(t, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", t)
                for t in target_ids
            )
            or parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or not evidence
        ):
            raise Blocked("INVALID_PARALLEL_CONFIGURATION")
        config = {
            "pool_id": "queue-" + digest(str(self.root))[:32],
            "target_ids": list(target_ids),
            "environment": environment,
            "max_parallel": len(target_ids),
        }
        with self.locked() as state:
            old = state.get("parallel")
            if old == config:
                return
            if any(
                t["status"] == "running"
                or t.get("browser_assignment")
                and t["status"] != "completed"
                for t in state["tasks"].values()
            ):
                raise Blocked("CANNOT_CHANGE_ACTIVE_PARALLEL_POOL")
            if any(
                t.get("spec", {}).get("environment") != environment for t in state["tasks"].values()
            ):
                raise Blocked("PARALLEL_TASK_ENVIRONMENT_MISMATCH")
            state["parallel"] = config
            state.setdefault("parallel_history", []).append(
                {"at": now(), "configuration": config, "evidence": evidence}
            )

    def configure_reviews(
        self, *, review_root=None, required_checks=None, evidence, context=None, stale_after_s=None
    ):
        """启用独立产物审核出站记录，不启动模型或改变浏览器任务及授权。"""
        if required_checks is None:
            from .projects import load_project

            defaults = getattr(load_project(self.project_id).adapter, "review_defaults", None)
            policy = defaults() if callable(defaults) else {}
            required_checks = policy.get("required_checks", ["content"])
        if (
            not evidence
            or not required_checks
            or not isinstance(required_checks, (list, tuple))
            or any(
                not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", key)
                for key in required_checks
            )
            or len(set(required_checks)) != len(required_checks)
            or context is not None
            and not isinstance(context, dict)
        ):
            raise Blocked("INVALID_REVIEW_CONFIGURATION")
        from .review_queue import ReviewQueue, validate_stale_after

        if stale_after_s is not None:
            validate_stale_after(stale_after_s)
        with self.locked() as state:
            previous = state.get("reviews")
            effective_stale = (
                stale_after_s
                if stale_after_s is not None
                else previous.get("stale_after_s", 120)
                if previous
                else 600
            )
            config = {
                "root": str(Path(review_root or self.root / "reviews").resolve()),
                "required_checks": list(required_checks),
                "context": copy.deepcopy(context or {}),
            }
            # 既有无期限字段的配置保持原结构和120秒政策；显式变化必须拒绝。
            if not previous or "stale_after_s" in previous:
                config["stale_after_s"] = effective_stale
            if previous and (
                previous != config or effective_stale != previous.get("stale_after_s", 120)
            ):
                raise Blocked("REVIEW_CONFIGURATION_ALREADY_BOUND")
            ReviewQueue(
                config["root"], project_id=self.project_id, stale_after_s=effective_stale
            ).snapshot()
            state["reviews"] = config
            state.setdefault("review_policy_history", []).append(
                {"at": now(), "evidence": evidence}
            )

    @contextmanager
    def locked(self):
        """持有文件锁读取最新队列，退出事务时仅在内容变化后原子保存。"""
        with (self.root / "queue.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            existed = self.path.exists()
            state = (
                json.loads(self.path.read_text())
                if existed
                else {
                    "schema": 1,
                    "project_id": self.project_id,
                    "sealed": False,
                    "tasks": {},
                    "drafts": {},
                    "baselines": [],
                    "blocking_item": None,
                }
            )
            previous = copy.deepcopy(state)
            if state.get("project_id", "example") != self.project_id:
                raise Blocked("PROJECT_QUEUE_MISMATCH")
            state["project_id"] = self.project_id
            yield state
            if not existed or state != previous:
                atomic_json(self.path, state)

    def save_draft(self, task_id, *, completed_parts, pending, dependencies, cursor):
        """保存计划续写位置与依赖；禁止回退覆盖已完成的草稿部分。"""
        with self.locked() as state:
            old = state["drafts"].get(task_id)
            if old and (
                cursor < old["cursor"]
                or completed_parts[: len(old["completed_parts"])] != old["completed_parts"]
            ):
                raise Blocked("DRAFT_REWRITE_REQUIRES_NEW_REVISION")
            state["drafts"][task_id] = {
                "completed_parts": completed_parts,
                "pending": pending,
                "dependencies": dependencies,
                "cursor": cursor,
                "saved_at": now(),
                "status": "draft",
            }

    def enqueue(
        self,
        task_id,
        spec,
        release,
        authorization,
        *,
        dependencies=(),
        baseline_ref=None,
        prepared_draft_hash=None,
        request_dispatch=False,
        _continuation=None,
    ):
        """完整校验输入、Action 版本、授权和依赖后发布 ready 任务。"""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", task_id):
            raise Blocked("INVALID_TASK_ID")
        # 先完成所有校验，再发布完整任务；动态方案引用在领取时绑定。
        # 草稿和半写入文件都不能进入可执行集合。
        from .input_preparation import materialize_spec
        from .projects import load_project

        registry = json.loads((Path(release) / "actions.json").read_text())
        project = load_project(self.project_id)
        spec = materialize_spec(
            spec,
            project=project,
            force=registry.get("input_preparation_contract_version") == 1,
        )
        plan = compile_plan(spec, release)
        from .queue_integrity import validate_failure_policy

        try:
            validate_failure_policy(spec, plan, release)
        except ValueError as error:
            raise Blocked(str(error)) from error
        from .operation_ledger import feedback_count, ppt_count, upload_budget_matches

        if plan["project_id"] != self.project_id:
            raise Blocked("PROJECT_QUEUE_MISMATCH")
        project.validate_authorization_environment(plan, authorization)
        if (
            authorization.get("confirmed") is not True
            or authorization.get("project_id", "example") != self.project_id
            or authorization.get("ppt_limit") != ppt_count(plan)
            or authorization.get("feedback_limit", 0) != feedback_count(plan)
            or not upload_budget_matches(plan, authorization)
        ):
            raise Blocked("TASK_AUTHORIZATION_REQUIRED")
        if authorization.get("create_limit") != sum(s["after"] == "created" for s in plan["steps"]):
            raise Blocked("TASK_CREATION_BUDGET_MISMATCH")
        if baseline_ref and (
            authorization["create_limit"] != 0 or any(s["op"] != "wait" for s in plan["steps"])
        ):
            raise Blocked("BASELINE_REFERENCE_IS_READ_ONLY")
        task = {
            "id": task_id,
            "project_id": self.project_id,
            "spec": copy.deepcopy(spec),
            "release": str(Path(release).resolve()),
            "authorization": copy.deepcopy(authorization),
            "dependencies": list(dependencies),
            "baseline_ref": baseline_ref,
            "status": "ready",
            "version": 1,
        }
        from .queue_integrity import seal_payload

        with self.locked() as state:
            if state["sealed"] and _continuation is None:
                raise Blocked("BATCH_SEALED")
            if state.get("parallel") and plan["environment"] != state["parallel"]["environment"]:
                raise Blocked("PARALLEL_TASK_ENVIRONMENT_MISMATCH")
            if task_id in state["tasks"]:
                raise Blocked("DUPLICATE_TASK_ID")
            if any(dep not in state["tasks"] for dep in dependencies):
                raise Blocked("UNKNOWN_DEPENDENCY")
            staged = state.get("input_drafts", {}).get(task_id)
            if staged and prepared_draft_hash != digest(staged):
                raise Blocked("INPUT_DRAFT_CHANGED_OR_NOT_PUBLISHED")
            if prepared_draft_hash and not staged:
                raise Blocked("INPUT_DRAFT_MISSING")
            if _continuation is not None:
                self._bind_continuation(state, task, plan, _continuation)
            seal_payload(task)
            state["tasks"][task_id] = task
            if request_dispatch:
                control = state.setdefault("dispatch", {"automatic": True, "requested": []})
                control["requested"].append(task_id)
            state["drafts"].pop(task_id, None)
            state.get("input_drafts", {}).pop(task_id, None)

    def append_continuation(
        self, task_id, spec, release, authorization, *, predecessor, target_id, source, evidence
    ):
        """在运行中的已封口队列，接续已归还标签的同一业务对象。"""
        if any(
            not isinstance(value, str) or not value.strip()
            for value in (predecessor, target_id, source, evidence)
        ):
            raise Blocked("CONTINUATION_SOURCE_AND_EVIDENCE_REQUIRED")
        self.enqueue(
            task_id,
            spec,
            release,
            authorization,
            dependencies=(predecessor,),
            _continuation={
                "predecessor": predecessor,
                "target_id": target_id,
                "source": source,
                "evidence": evidence,
            },
        )

    def _bind_continuation(self, state, task, plan, continuation):
        from .parallel_queue import verify_parallel_releases

        parallel = state.get("parallel") or {}
        tasks = state["tasks"]
        if (
            not state["sealed"]
            or not parallel
            or state.get("blocking_item")
            or (self.root / "STOP").exists()
            or not any(row["status"] == "running" for row in tasks.values())
        ):
            raise Blocked("CONTINUATION_ACTIVE_SEALED_PARALLEL_QUEUE_REQUIRED")
        target_id = continuation["target_id"]
        predecessor = tasks[continuation["predecessor"]]
        released_block = predecessor["status"] == "blocked" and predecessor.get(
            "released_browser_assignment"
        )
        previous = predecessor.get("browser_assignment") or released_block or {}
        release = predecessor.get("browser_release") or {}
        receipt = release.get("receipt") or {}
        if (
            (predecessor["status"] != "completed" and not released_block)
            or target_id not in parallel["target_ids"]
            or previous.get("target_id") != target_id
            or previous.get("pool_id") != parallel["pool_id"]
            or previous.get("environment") != parallel["environment"]
            or not previous.get("lease_id")
            or release.get("lease_id") != previous["lease_id"]
            or receipt.get("released") is not True
            or receipt.get("target_id") != target_id
        ):
            raise Blocked("CONTINUATION_PREDECESSOR_TAB_NOT_RELEASED")
        if any(
            row["status"] != "completed"
            and row.get("browser_assignment", {}).get("target_id") == target_id
            for row in tasks.values()
        ):
            raise Blocked("CONTINUATION_TARGET_ALREADY_ASSIGNED")
        identity = (predecessor.get("result") or {}).get("identity") or {}
        if (
            not identity.get("object_id")
            or not identity.get("url")
            or plan.get("initial_identity") != identity
            or plan["start_url"] != identity["url"]
            or task["authorization"]["create_limit"] != 0
        ):
            raise Blocked("CONTINUATION_OBJECT_MISMATCH")
        # 正常启动只为当时的计划准备模型环境；接续不能变更运行进程的配置。
        if any(step.get("allow_jev") for step in plan["steps"]):
            raise Blocked("CONTINUATION_REQUIRES_NEW_MODEL_PREFLIGHT")
        verify_parallel_releases({"tasks": {task["id"]: task}})
        task["spec"]["continuation"] = {
            **continuation,
            "prior_lease_id": previous["lease_id"],
            "predecessor_status": predecessor["status"],
            "at": now(),
        }
        if released_block:
            # 只传播已审计的标签和对象归属，旧任务的失败不满足普通业务依赖。
            task["dependencies"] = []
        # 直接发布已有调度器认识的新租约；旧进程原子读取后即可领取。
        task["browser_assignment"] = {
            "schema": 1,
            "pool_id": parallel["pool_id"],
            "task_id": task["id"],
            "target_id": target_id,
            "lease_id": uuid.uuid4().hex,
            "environment": parallel["environment"],
            "queue_root": str(self.root),
            "run_dir": str(self.root / "runs" / task["id"]),
        }

    def stage_input_draft(
        self,
        task_id,
        spec,
        release,
        authorization,
        *,
        dependencies=(),
        baseline_ref=None,
    ):
        """Pending text stays outside runnable tasks; independent work is unaffected."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", task_id) or not isinstance(spec, dict):
            raise Blocked("INVALID_INPUT_DRAFT")
        verify_release(release)
        draft = {
            "spec": copy.deepcopy(spec),
            "release": str(Path(release).resolve()),
            "authorization": copy.deepcopy(authorization),
            "dependencies": list(dependencies),
            "baseline_ref": copy.deepcopy(baseline_ref),
            "saved_at": now(),
        }
        with self.locked() as state:
            if state["sealed"] or task_id in state["tasks"]:
                raise Blocked("CANNOT_STAGE_PUBLISHED_OR_SEALED_TASK")
            drafts = state.setdefault("input_drafts", {})
            if task_id in drafts:
                archive = (
                    self.root
                    / "input-draft-history"
                    / task_id
                    / (digest(drafts[task_id]) + ".json")
                )
                atomic_json(archive, drafts[task_id])
            drafts[task_id] = draft
        return digest(draft)

    def publish_input_draft(self, task_id, *, scenario_references=None, scenario_input_keys=None):
        """将准备完成的文本草稿编译入队，未完成的输入继续保持不可执行。"""
        from .input_preparation import bind_scenarios

        with self.locked() as state:
            draft = copy.deepcopy(state.get("input_drafts", {}).get(task_id))
        if draft is None:
            raise Blocked("INPUT_DRAFT_MISSING")
        spec = draft["spec"]
        if scenario_references is not None:
            spec = bind_scenarios(spec, scenario_references, scenario_input_keys)
        spec["status"] = "ready"
        self.enqueue(
            task_id,
            spec,
            draft["release"],
            draft["authorization"],
            dependencies=draft["dependencies"],
            baseline_ref=draft["baseline_ref"],
            prepared_draft_hash=digest(draft),
        )
        return task_id

    def revise_pending(
        self,
        task_id,
        *,
        spec,
        release,
        dependencies,
        reason,
        evidence,
        authorization=None,
    ):
        """Publish a complete checked revision; never edit a claimed route."""
        if not reason or not evidence:
            raise Blocked("QUEUE_REVISION_EVIDENCE_REQUIRED")
        from .input_preparation import materialize_spec
        from .projects import load_project

        registry = json.loads((Path(release) / "actions.json").read_text())
        spec = materialize_spec(
            spec,
            project=load_project(self.project_id),
            force=registry.get("input_preparation_contract_version") == 1,
        )
        plan = compile_plan(spec, release)
        from .queue_integrity import validate_failure_policy

        try:
            validate_failure_policy(spec, plan, release)
        except ValueError as error:
            raise Blocked(str(error)) from error
        from .operation_ledger import feedback_count, ppt_count, upload_budget_matches
        from .queue_integrity import dependency_cycle, seal_payload

        with self.locked() as state:
            task = state["tasks"][task_id]
            if task["status"] not in {"ready", "draft"}:
                raise Blocked("CANNOT_REVISE_CLAIMED_TASK")
            next_auth = authorization if authorization is not None else task["authorization"]
            if (
                plan["project_id"] != self.project_id
                or next_auth.get("confirmed") is not True
                or next_auth.get("project_id", "example") != self.project_id
                or ppt_count(plan) != next_auth.get("ppt_limit")
                or feedback_count(plan) != next_auth.get("feedback_limit", 0)
                or not upload_budget_matches(plan, next_auth)
                or sum(s["after"] == "created" for s in plan["steps"])
                != next_auth.get("create_limit")
            ):
                raise Blocked("REVISION_CHANGES_AUTHORIZATION")
            if any(dep not in state["tasks"] for dep in dependencies):
                raise Blocked("UNKNOWN_DEPENDENCY")
            old = copy.deepcopy(task)
            task.update(
                spec=copy.deepcopy(spec),
                release=str(Path(release).resolve()),
                dependencies=list(dependencies),
                authorization=copy.deepcopy(next_auth),
                version=task["version"] + 1,
            )
            seal_payload(task)
            if dependency_cycle(state["tasks"], task_id):
                raise Blocked("QUEUE_DEPENDENCY_CYCLE")
            archive = self.root / "revisions" / task_id / (str(old["version"]) + ".json")
            if archive.exists():
                raise Blocked("QUEUE_REVISION_ARCHIVE_EXISTS")
            atomic_json(archive, old)
            state.setdefault("planning_revisions", []).append(
                {
                    "task": task_id,
                    "reason": reason,
                    "evidence": evidence,
                    "previous": str(archive),
                    "at": now(),
                }
            )

    def seal(self):
        """声明本批计划已全部准备；队列清空或有明确阻塞时可以结束。"""
        with self.locked() as state:
            if state.get("input_drafts"):
                raise Blocked("INPUT_PREPARATION_PENDING")
            state["sealed"] = True

    def hold_platform(self, platform, *, reason, evidence):
        """Durable scheduling gate; retain task receipts and failure history."""
        if not platform or not reason or not evidence:
            raise Blocked("PLATFORM_HOLD_REQUIRES_EVIDENCE")
        with self.locked() as state:
            state.setdefault("platform_holds", {})[platform] = {
                "reason": reason,
                "evidence": evidence,
                "at": now(),
                "resume_requires": "explicit human instruction",
            }

    @staticmethod
    def task_platform(task):
        """从任务计划中获取平台，供平台暂停和依赖隔离使用。"""
        from .queue_integrity import task_platform

        return task_platform(task)

    def hold_actions(self, family, *, action_ids, reason, evidence):
        """暂停涉及指定 Action 的待执行任务，并记录暂停原因和依据。"""
        if not family or not action_ids or not reason or not evidence:
            raise Blocked("ACTION_HOLD_REQUIRES_EVIDENCE")
        with self.locked() as state:
            state.setdefault("action_holds", {})[family] = {
                "action_ids": list(action_ids),
                "reason": reason,
                "evidence": evidence,
                "at": now(),
                "resume_requires": "explicit human instruction",
            }

    def update_dispatch(self, *, automatic=None, requested=None, active=False, fresh=False):
        """在同一领取锁中切换补位策略或登记使用者点选的路线。"""
        with self.locked() as state:
            from .queue_integrity import eligibility

            if requested is not None:
                if not requested or any(key not in state["tasks"] for key in requested):
                    raise Blocked("UNKNOWN_DISPATCH_ROUTE")
                for key in requested:
                    problem = eligibility(state, key, check_capacity=False)
                    if problem:
                        raise Blocked("ROUTE_NOT_READY:" + problem)
            control = state.setdefault("dispatch", {"automatic": active, "requested": []})
            if fresh:
                control["requested"] = []
            if automatic is not None:
                control["automatic"] = automatic
            if requested:
                control["requested"] = list(dict.fromkeys([*control["requested"], *requested]))
            return copy.deepcopy(control)

    @staticmethod
    def awaiting_manual_route(state):
        """还有待领路线但未开启补位，也没有手动指定的待领路线。"""
        control = state.get("dispatch", {})
        return not control.get("automatic", True) and not any(
            state["tasks"].get(key, {}).get("status") == "ready"
            for key in control.get("requested", [])
        ) and any(task["status"] == "ready" for task in state["tasks"].values())

    def parallel_entry_url(self, task):
        """只有冻结计划明确支持入口恢复时，才可领取到其他页面。"""
        if not self.requires_exact_queue_entry or task.get("baseline_ref"):
            return None
        start = task["spec"]["start_url"]
        key = (task["release"], task.get("payload_hash") or digest(task["spec"]))
        if key not in self._parallel_entries:
            config = Path(task["release"]) / "projects" / self.project_id / "project.json"
            policy = json.loads(config.read_text()).get("entry_guard") if config.is_file() else None
            guard = compile_plan(task["spec"], task["release"]).get("entry_guard") if policy else None
            self._parallel_entries[key] = None if guard and guard["fallback_url"] == start else start
        return self._parallel_entries[key]

    def claim(self, owner, *, target_id=None, target_url=None):
        """在锁内选择依赖满足、未暂停的唯一任务，并写入领取状态。"""
        with self.locked() as state:
            parallel = state.get("parallel")
            running = [t for t in state["tasks"].values() if t["status"] == "running"]
            if state["blocking_item"] or len(running) >= (
                len(parallel["target_ids"]) if parallel else 1
            ):
                return None
            if parallel:
                if target_id not in parallel["target_ids"]:
                    raise Blocked("PARALLEL_TARGET_REQUIRED")
                if any(
                    t.get("browser_assignment", {}).get("target_id") == target_id for t in running
                ):
                    return None
            elif target_id is not None:
                raise Blocked("PARALLEL_NOT_CONFIGURED")
            from .queue_integrity import eligibility, verify_payload

            invalid = [task["id"] for task in state["tasks"].values() if not verify_payload(task)]
            if invalid:
                raise Blocked("QUEUE_PAYLOAD_CHANGED: " + invalid[0])

            control = state.get("dispatch", {})
            requested = control.get("requested", [])
            candidates = list(requested)
            if control.get("automatic", True):
                candidates.extend(key for key in state["tasks"] if key not in requested)
            for key in candidates:
                task = state["tasks"][key]
                if parallel:
                    assignment = task.get("browser_assignment")
                    if assignment and assignment["target_id"] != target_id:
                        continue
                    if any(
                        other["id"] != task["id"]
                        and other["status"] != "completed"
                        and other.get("browser_assignment", {}).get("target_id") == target_id
                        for other in state["tasks"].values()
                    ):
                        continue
                problem = eligibility(state, task["id"])
                if problem in {
                    "missing_dependency",
                    "dependency_cycle",
                    "action_catalog_unverifiable",
                }:
                    raise Blocked("QUEUE_INTEGRITY: " + task["id"] + ":" + problem)
                if problem is None:
                    if parallel and not task.get("browser_assignment"):
                        entry = self.parallel_entry_url(task)
                        if entry is not None and entry != target_url:
                            continue
                        task["browser_assignment"] = {
                            "schema": 1,
                            "pool_id": parallel["pool_id"],
                            "task_id": task["id"],
                            "target_id": target_id,
                            "lease_id": uuid.uuid4().hex,
                            "environment": parallel["environment"],
                            "queue_root": str(self.root),
                            "run_dir": str(self.root / "runs" / task["id"]),
                            **({"entry_url": entry} if entry is not None else {}),
                        }
                    if key in requested:
                        requested.remove(key)
                    task.update(status="running", owner=owner, claimed_at=now())
                    return copy.deepcopy(task)
        return None

    def block_before_dispatch(self, task_id, *, reason, evidence):
        """记录已就绪任务的入口阻塞，不领取任务或占用任何浏览器标签。"""
        with self.locked() as state:
            task = state["tasks"][task_id]
            if (
                task["status"] != "ready" or task.get("attempt_archive")
                or task.get("claimed_at") or task.get("browser_assignment")
            ):
                raise Blocked("TASK_NOT_READY_FOR_PREFLIGHT_BLOCK")
            finished_at = now()
            result = {
                "status": "blocked", "reason": reason, "actions": {},
                "block_review": {"state": "mechanical"},
                "dispatch_preflight": evidence,
            }
            task.update(
                status="blocked", result=result, finished_at=finished_at,
                block_scope="dependency", block_scope_basis="entry_blocked_before_dispatch",
            )
            task.setdefault("first_failure", copy.deepcopy(result))
            task.setdefault("failures", []).append({"at": finished_at, "result": result})
            requested = state.get("dispatch", {}).get("requested", [])
            if task_id in requested:
                requested.remove(task_id)

    @staticmethod
    def can_cancel_pending(task):
        """只有从未领取的待执行路线才可从队列撤回。"""
        return (
            (task["status"] == "ready" or (
                task["status"] == "blocked" and (task.get("result") or {}).get("dispatch_preflight")
            ))
            and not any(task.get(field) for field in (
                "claimed_at", "browser_assignment", "released_browser_assignment", "attempt_archive",
            ))
        )

    def cancel_pending(self, task_id):
        """与领取共用队列锁，完整撤回待领路线和它的手动派发请求。"""
        with self.locked() as state:
            tasks = state["tasks"]
            task = tasks.get(task_id)
            if not task:
                return
            if not self.can_cancel_pending(task):
                raise Blocked("TASK_ALREADY_CLAIMED")
            if any(
                task_id in item.get("dependencies", ())
                for group in ("tasks", "drafts", "input_drafts")
                for item in state.get(group, {}).values()
            ):
                raise Blocked("TASK_HAS_DEPENDENTS")
            del tasks[task_id]
            requested = state.get("dispatch", {}).get("requested", [])
            if task_id in requested:
                requested.remove(task_id)

    def set_task_pause(self, task_id, paused):
        """在原任务的停止检查点暂停，恢复后沿用同一计划和断点。"""
        with self.locked() as state:
            task = state["tasks"].get(task_id)
            if not task or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", task_id):
                raise Blocked("UNKNOWN_DISPATCH_ROUTE")
            out = self.root / "runs" / task_id
            stop = out / "STOP"
            if paused and task["status"] == "running":
                if not task.get("operator_pause"):
                    if stop.exists() or state.get("blocking_item") or (self.root / "STOP").exists():
                        raise Blocked("TASK_ALREADY_STOPPING")
                    out.mkdir(parents=True, exist_ok=True)
                    stop.touch()
                    task["operator_pause"] = True
                return "pausing"
            if not paused and task["status"] == "paused" and task.get("operator_pause"):
                stop.unlink(missing_ok=True)
                task.pop("operator_pause")
                task["status"] = "ready"
                return "ready"
            raise Blocked("TASK_PAUSE_STATE_CHANGED")

    def finish(self, task_id, result):
        """保存任务终态与对象基准；失败按配置升级为批次或依赖范围阻塞。"""
        start_review = False
        with self.locked() as state:
            task = state["tasks"][task_id]
            if task["status"] != "running":
                raise Blocked("TASK_NOT_OWNED_RUNNING")
            task["result"] = result
            if result.get("liveness"):
                task["liveness"] = result["liveness"]
            task["finished_at"] = now()
            task["status"] = "completed" if result.get("status") == "completed" else "blocked"
            if task.get("operator_pause"):
                if (task["status"] == "blocked" and result.get("reason") == "USER_STOP"
                        and not state.get("blocking_item") and not (self.root / "STOP").exists()):
                    task["status"] = "paused"
                    return
                task.pop("operator_pause")
            if task["status"] == "blocked":
                from .queue_integrity import failure_scope

                task.setdefault("first_failure", copy.deepcopy(result))
                task.setdefault("failures", []).append(
                    {"at": now(), "result": copy.deepcopy(result)}
                )
                scope, basis = failure_scope(state, task, result)
                task["block_scope"] = scope
                task["block_scope_basis"] = basis
                if scope == "global":
                    add_global_block(state, task_id)
                # 草稿与续写游标仍由同一事务保存，异常接续后不丢编写进度。
            elif result.get("identity") and task["spec"].get("mode") == "complete":
                state["baselines"].append(
                    {
                        "project_id": self.project_id,
                        "identity": result["identity"],
                        "bindings": result.get("bindings", {}),
                        "task_id": task_id,
                        "generated_at": now(),
                        "version_evidence": task["spec"].get("version_evidence"),
                        "eligible": True,
                        "mode": "complete",
                        "data": task["spec"]["inputs"],
                    }
                )
            if state.get("reviews") and task["status"] == "completed" and result.get("identity"):
                state.setdefault("review_outbox", {}).setdefault(
                    task_id,
                    {
                        "status": "awaiting_artifacts",
                        "identity": copy.deepcopy(result["identity"]),
                        "source_result_hash": digest(result),
                    },
                )
                start_review = True
        if start_review:
            from .review_dispatch import start_preparation

            start_preparation(self, task_id)

    def resolve_block(self, task_id, *, category, cause, decision, evidence):
        """记录已确认的阻塞结论，再按允许策略恢复独立任务。"""
        if (
            category not in {"executor", "product", "data", "undeveloped"}
            or not cause
            or not evidence
        ):
            raise Blocked("BLOCK_CONCLUSION_REQUIRED")
        if decision not in {"resume_same", "leave_blocked"} or (
            decision == "resume_same" and category != "executor"
        ):
            raise Blocked("INVALID_BLOCK_RESOLUTION")
        with self.locked() as state:
            task = state["tasks"][task_id]
            if task["status"] != "blocked":
                raise Blocked("TASK_NOT_BLOCKED")
            if decision == "resume_same" and task.get("released_browser_assignment"):
                raise Blocked("RELEASED_BLOCKED_TASK_NOT_RESUMABLE")
            if task.get("child_pid"):
                try:
                    os.kill(task["child_pid"], 0)
                except ProcessLookupError:
                    pass
                else:
                    raise Blocked("CHILD_STILL_ALIVE: do not resume twice")
            task.setdefault("resolutions", []).append(
                {
                    "category": category,
                    "cause": cause,
                    "decision": decision,
                    "evidence": evidence,
                    "at": now(),
                }
            )
            task["status"] = "ready" if decision == "resume_same" else "blocked"
            clear_global_block(state, task_id)
            if decision == "resume_same":
                (self.root / "runs" / task_id / "STOP").unlink(missing_ok=True)
            # 依赖任务必须等结果完成；独立任务是否继续由失败隔离策略决定。

    def release_resolved_task(self, task_id, session_file=None, *, pool=None):
        """归还已审结的安全租约，保留原失败及派发记录。"""
        from .browser import WorkerPoolSession
        from .queue_heartbeat import process_alive
        from .queue_integrity import blocked_tab_release_is_proven, verify_payload
        from .task_binding import SCOPE_FIELDS, validate_binding

        with self.locked() as state:
            task = state["tasks"][task_id]
            if task.get("released_browser_assignment") and task["status"] == "blocked":
                return copy.deepcopy(task["browser_release"])
            resolutions = task.get("resolutions") or []
            parallel = state.get("parallel") or {}
            assignment = task.get("browser_assignment") or {}
            reviewed_readonly = bool(
                resolutions
                and resolutions[-1].get("category") == "executor"
                and task.get("block_scope") == "global"
                and Path(resolutions[-1].get("evidence") or "").is_file()
            )
            if (
                task["status"] != "blocked"
                or (task.get("block_scope") != "dependency" and not reviewed_readonly)
                or state.get("blocking_policy") != "dependency_isolation"
                or state.get("blocking_item")
                or not resolutions
                or resolutions[-1].get("decision") != "leave_blocked"
                or not resolutions[-1].get("evidence")
                or assignment.get("target_id") not in parallel.get("target_ids", [])
                or assignment.get("pool_id") != parallel.get("pool_id")
                or assignment.get("task_id") != task_id
                or not verify_payload(task)
                or (task.get("child_pid") and process_alive(task["child_pid"]) is not False)
            ):
                raise Blocked("RESOLVED_TASK_RELEASE_NOT_SAFE")
            out = self.root / "runs" / task_id
            plan = json.loads((out / "plan.json").read_text())
            binding = json.loads((out / "task-binding.json").read_text())
            result_hash = (task.get("result") or {}).get("plan_hash")
            if binding != {**assignment, "plan_hash": result_hash}:
                raise Blocked("RESOLVED_TASK_RELEASE_BINDING_MISMATCH")
            validate_binding(binding, environment=parallel["environment"], run_dir=out, plan=plan)
            if not blocked_tab_release_is_proven(task, plan, reviewed_readonly=reviewed_readonly):
                raise Blocked("RESOLVED_TASK_RELEASE_DELIVERY_UNPROVEN")
            if pool is None and not session_file:
                raise Blocked("RESOLVED_TASK_RELEASE_SESSION_REQUIRED")
            control = pool if pool is not None else WorkerPoolSession(session_file)
            receipt = control.release_task(
                {key: binding[key] for key in SCOPE_FIELDS}, completed=True
            )
            if (
                receipt.get("released") is not True
                or receipt.get("target_id") != binding["target_id"]
            ):
                raise Blocked("RESOLVED_TASK_RELEASE_RECEIPT_INVALID")
            task["browser_release"] = {"lease_id": binding["lease_id"], "receipt": receipt}
            task["released_browser_assignment"] = task.pop("browser_assignment")
            return copy.deepcopy(task["browser_release"])

    def reconcile_released_steps(self, task_id, *, recovered, obsolete, evidence):
        """核销已归还标签的旧步骤，保留原派发、首次失败和独立用例结果。

        recovered 将旧步骤映射到同一对象接续中已验证的 (任务ID, 步骤ID)。
        obsolete 记录经页面回读确认无需执行的旧步骤及其原因。
        """
        from .queue_integrity import blocked_tab_release_is_proven, verify_payload

        evidence = Path(evidence).resolve()
        if not evidence.is_file():
            raise Blocked("STEP_RECONCILIATION_EVIDENCE_REQUIRED")
        with self.locked() as state:
            tasks = state["tasks"]
            task = tasks[task_id]
            resolution = (task.get("resolutions") or [{}])[-1]
            release = task.get("browser_release") or {}
            assignment = task.get("released_browser_assignment") or {}
            if (
                task["status"] != "blocked"
                or resolution.get("category") != "executor"
                or resolution.get("decision") != "leave_blocked"
                or not assignment
                or release.get("lease_id") != assignment.get("lease_id")
                or (release.get("receipt") or {}).get("released") is not True
                or not verify_payload(task)
            ):
                raise Blocked("STEP_RECONCILIATION_REQUIRES_RELEASED_EXECUTOR_BLOCK")
            plan = json.loads((self.root / "runs" / task_id / "plan.json").read_text())
            result = task["result"]
            if (
                result.get("plan_hash") != digest(plan)
                or not blocked_tab_release_is_proven(task, plan)
            ):
                raise Blocked("STEP_RECONCILIATION_DELIVERY_UNPROVEN")
            remaining = {step["id"]: step for step in plan["steps"][result["index"] :]}
            if (
                recovered.keys() & obsolete.keys()
                or remaining.keys() != recovered.keys() | obsolete.keys()
            ):
                raise Blocked("STEP_RECONCILIATION_MUST_COVER_REMAINDER")
            checked_steps = {item.get("step_id") for item in plan.get("case_expectations", [])}
            if obsolete.keys() & checked_steps:
                raise Blocked("STEP_RECONCILIATION_CANNOT_OMIT_CASE_CHECK")

            records = {}
            for old_id, (next_id, step_id) in recovered.items():
                successor = tasks[next_id]
                cursor, visited = next_id, set()
                while cursor in tasks and cursor not in visited and cursor != task_id:
                    visited.add(cursor)
                    cursor = tasks[cursor]["spec"].get("continuation", {}).get("predecessor")
                proof = successor.get("result") or {}
                verified = proof.get("actions", {}).get(step_id, {})
                next_plan = json.loads((self.root / "runs" / next_id / "plan.json").read_text())
                next_step = next(
                    (step for step in next_plan["steps"] if step["id"] == step_id), {}
                )
                same_action = all(
                    next_step.get(field) == remaining[old_id].get(field)
                    for field in ("op", "action_ref", "after")
                )
                if (
                    cursor != task_id
                    or proof.get("identity") != result.get("identity")
                    or verified.get("status") != "verified"
                    or proof.get("plan_hash") != digest(next_plan)
                    or not same_action
                    or not verify_payload(successor)
                ):
                    raise Blocked("STEP_RECONCILIATION_SUCCESSOR_UNPROVEN: " + old_id)
                records[old_id] = {"status": "recovered", "task": next_id, "step": step_id}
            for step_id, cause in obsolete.items():
                if not isinstance(cause, str) or not cause.strip():
                    raise Blocked("STEP_RECONCILIATION_REASON_REQUIRED: " + step_id)
                records[step_id] = {"status": "not_applicable", "reason": cause}
            current = task.get("step_reconciliation")
            proof = {"evidence": str(evidence), "plan_hash": result["plan_hash"], "steps": records}
            if current and proof != {key: value for key, value in current.items() if key != "at"}:
                raise Blocked("STEP_RECONCILIATION_ALREADY_RECORDED")
            if not current:
                task["step_reconciliation"] = {**proof, "at": now()}
            return copy.deepcopy(task["step_reconciliation"])

    def archive_reviewed_attempt(self, task_id, *, reason, evidence):
        """结束已复核的历史路线，保留原结果、派发记录和未执行步骤。"""
        from .queue_heartbeat import process_alive

        evidence = Path(evidence).resolve()
        if not isinstance(reason, str) or not reason.strip() or not evidence.is_file():
            raise Blocked("ATTEMPT_ARCHIVE_EVIDENCE_REQUIRED")
        with self.locked() as state:
            task = state["tasks"][task_id]
            status = task["status"]
            decision = (task.get("resolutions") or [{}])[-1]
            reviewed_block = status == "blocked" and decision.get("decision") == "leave_blocked"
            never_started = status == "ready" and not any(
                task.get(field) for field in ("result", "child_pid", "claimed_at", "browser_assignment")
            )
            if (
                not (reviewed_block or never_started)
                or (task.get("child_pid") and process_alive(task["child_pid"]) is not False)
                or task.get("step_reconciliation")
            ):
                raise Blocked("ATTEMPT_ARCHIVE_REQUIRES_REVIEWED_OR_UNSTARTED_TASK")
            archived = {"reason": reason.strip(), "evidence": str(evidence)}
            if "attempt_archive" in task:
                previous = task["attempt_archive"]
                if any(previous.get(key) != value for key, value in archived.items()):
                    raise Blocked("ATTEMPT_ARCHIVE_ALREADY_RECORDED")
                return copy.deepcopy(previous)
            task["attempt_archive"] = {**archived, "at": now()}
            return copy.deepcopy(task["attempt_archive"])

    def baseline(self, ref):
        """按平台、模式、版本与条件选取最新合格方案，供只读检查复用。"""
        state = json.loads(self.path.read_text())
        if ref.get("platform") in state.get("platform_holds", {}):
            raise Blocked("PLATFORM_BASELINE_ON_HOLD")
        if (
            state.get("project_id", "example") != self.project_id
            or ref.get("project_id", self.project_id) != self.project_id
        ):
            raise Blocked("PROJECT_BASELINE_MISMATCH")
        matches = [
            b
            for b in state["baselines"]
            if b["eligible"]
            and b.get("project_id", "example") == self.project_id
            and b["mode"] == ref.get("mode", "complete")
            and b["identity"]["platform"] == ref["platform"]
            and b["version_evidence"]
            and b["version_evidence"].get("version") == ref["version"]
            and (
                not ref.get("after")
                or datetime.fromisoformat(b["generated_at"]) > datetime.fromisoformat(ref["after"])
            )
            and all(b.get("data", {}).get(k) == v for k, v in ref.get("data", {}).items())
        ]
        if not matches:
            raise Blocked("LATEST_ELIGIBLE_BASELINE_MISSING")
        return max(matches, key=lambda b: b["generated_at"])

    def repair_runtime(self, task_id, new_release, *, cause, evidence, renew_unarmed_timeout=False):
        """Explicit, archived repair transition; never change business semantics."""
        if not cause or not evidence:
            raise Blocked("REPAIR_EVIDENCE_REQUIRED")
        manifest = verify_release(new_release)
        with self.locked() as state:
            task = state["tasks"][task_id]
            if task["status"] != "blocked":
                raise Blocked("REPAIR_REQUIRES_BLOCKED_TASK")
            if task.get("released_browser_assignment"):
                raise Blocked("RELEASED_BLOCKED_TASK_NOT_RESUMABLE")
            if task.get("child_pid"):
                try:
                    os.kill(task["child_pid"], 0)
                except ProcessLookupError:
                    pass
                else:
                    raise Blocked("CHILD_STILL_ALIVE")
            out = self.root / "runs" / task_id
            old_plan = json.loads((out / "plan.json").read_text())
            new_spec = copy.deepcopy(task["spec"])
            new_spec.update(
                action_version=manifest["version"],
                start_url=old_plan["start_url"],
                initial_identity=old_plan.get("initial_identity"),
                initial_bindings=old_plan.get("initial_bindings", {}),
            )
            new_plan = compile_plan(new_spec, new_release)

            from .runtime_repair import migrate_entry_guard, same_route_semantics

            if not same_route_semantics(old_plan, new_plan):
                raise Blocked("REPAIR_CHANGES_PLAN_SEMANTICS")
            entry_path = out / "entry-guard.json"
            entry_guard = None
            if entry_path.exists():
                entry_record = json.loads(entry_path.read_text())
                previous_plans = []
                for prior in task.get("repairs", []):
                    archived = Path(prior["archive"]) / "plan.json"
                    if archived.is_file():
                        previous_plans.append(json.loads(archived.read_text()))
                # Older input revisions left an undispatched entry check on the preceding plan.
                revisions = task.get("input_revisions") or []
                if revisions and not entry_record.get("navigation_attempted"):
                    revision = revisions[-1]
                    archived = out / "input-revisions" / str(len(revisions)) / "plan.json"
                    if (
                        entry_record.get("plan_hash") == revision["old_plan_hash"]
                        and digest(old_plan) == revision["new_plan_hash"]
                        and str(archived.parent) == revision["archive"]
                        and archived.is_file()
                    ):
                        previous = json.loads(archived.read_text())
                        if digest(previous) == revision["old_plan_hash"] and all(
                            previous.get(key) == old_plan.get(key)
                            for key in ("project_id", "environment", "start_url", "entry_guard")
                        ):
                            entry_record["plan_hash"] = digest(old_plan)
                entry_guard = migrate_entry_guard(entry_record, old_plan, new_plan, previous_plans)
            state_file = out / "state.json"
            runtime_state = json.loads(state_file.read_text()) if state_file.exists() else None
            if runtime_state is None:
                prior = json.loads((out / "result.json").read_text())
                if not (
                    prior.get("preflight_blocked")
                    or prior.get("reason") == "SESSION_NOT_AVAILABLE"
                    and prior.get("browser_mutations") == 0
                ):
                    raise Blocked("MISSING_STATE_WITHOUT_PREFLIGHT_PROOF")
            if runtime_state is not None and renew_unarmed_timeout:
                step_id = old_plan["steps"][runtime_state["index"]]["id"]
                record = runtime_state.get("actions", {}).get(step_id, {})
                renewals = runtime_state.setdefault("timeout_renewals", {})
                if (
                    record.get("status") not in {"waiting", "reobserving"}
                    or record.get("armed_at_ms")
                    or ("receipt" in record and record["receipt"].get("dispatched") is not False)
                    or step_id in renewals
                ):
                    raise Blocked("TIMEOUT_RENEWAL_NOT_SAFE_OR_ALREADY_USED")
                renewals[step_id] = {
                    "previous": copy.deepcopy(record),
                    "cause": cause,
                    "at": now(),
                }
                record["elapsed"] = 0
            archive = out / "repairs" / str(len(task.get("repairs", [])) + 1)
            archive.mkdir(parents=True, exist_ok=False)
            for name in (
                "plan.json",
                "state.json",
                "authorization.json",
                "result.json",
                "entry-guard.json",
            ):
                if (out / name).exists():
                    (archive / name).write_bytes((out / name).read_bytes())
            if runtime_state is not None:
                runtime_state.setdefault("runtime_revisions", []).append(
                    {
                        "old_plan_hash": runtime_state["plan_hash"],
                        "new_plan_hash": digest(new_plan),
                        "cause": cause,
                        "evidence": evidence,
                        "at": now(),
                    }
                )
                runtime_state["plan_hash"] = digest(new_plan)
            auth = json.loads((out / "authorization.json").read_text())
            auth["plan_hash"] = digest(new_plan)
            # 沿用原创建额度预留哈希：armed 的创建先只读核查；
            # 尚未派发的创建继续使用同一份授权，不能重新多领一次额度。
            auth.setdefault("creation_reservation_hash", digest(old_plan))
            auth.setdefault("operation_reservation_hash", digest(old_plan))
            atomic_json(out / "plan.json", new_plan)
            if entry_guard is not None:
                atomic_json(entry_path, entry_guard)
            if runtime_state is not None:
                atomic_json(state_file, runtime_state)
            atomic_json(out / "authorization.json", auth)
            task.setdefault("repairs", []).append(
                {
                    "previous_release": task["release"],
                    "new_release": str(Path(new_release).resolve()),
                    "cause": cause,
                    "evidence": evidence,
                    "archive": str(archive),
                    "at": now(),
                }
            )
            task.update(release=str(Path(new_release).resolve()), spec=new_spec, status="ready")
            if task.get("payload_hash_version") == 2:
                from .queue_integrity import seal_payload

                seal_payload(task)
            clear_global_block(state, task_id)
            (out / "STOP").unlink(missing_ok=True)

    def reconcile_rejected_rpc(self, task_id, *, step_id, event_sha256, cause):
        """凭首次事件中的worker派发前拒绝，纠正本地批量填字的未知回执。

        仅接受原任务事件文件里eval被scope门禁拒绝的明确证据；没有此证据时不重放。
        原状态、原回执和时限履历另存，既不改变输入，也不预留新的业务额度。
        """
        import hashlib

        if not cause:
            raise Blocked("DELIVERY_RECONCILIATION_EVIDENCE_REQUIRED")
        with self.locked() as state:
            task = state["tasks"][task_id]
            if task["status"] != "blocked":
                raise Blocked("RECONCILIATION_REQUIRES_BLOCKED_TASK")
            if task.get("child_pid"):
                from .queue_heartbeat import process_alive

                if process_alive(task["child_pid"]):
                    raise Blocked("CHILD_STILL_ALIVE")
            out = self.root / "runs" / task_id
            raw = (out / "events.jsonl").read_bytes()
            if hashlib.sha256(raw).hexdigest() != event_sha256:
                raise Blocked("RECONCILIATION_EVENT_CHANGED")
            plan = json.loads((out / "plan.json").read_text())
            runtime = json.loads((out / "state.json").read_text())
            step = plan["steps"][runtime["index"]]
            record = runtime["actions"].get(step_id, {})
            if (
                step["id"] != step_id
                or step.get("op") != "fill_batch"
                or step.get("after") == "created"
                or record.get("status") != "uncertain"
            ):
                raise Blocked("RECONCILIATION_STEP_NOT_SAFE")
            events = [json.loads(line) for line in raw.decode().splitlines()]
            armed = [
                i
                for i, event in enumerate(events)
                if event.get("event") == "action_armed" and event.get("step") == step_id
            ]
            evidence = []
            for event in events[armed[-1] + 1 :] if armed else []:
                if event.get("operation") != "eval" or event.get("http_status") not in {
                    400,
                    403,
                    500,
                }:
                    continue
                try:
                    detail = json.loads(event.get("detail", ""))
                except (ValueError, TypeError):
                    continue
                if detail.get("reason") == "task_scope_required":
                    evidence.append(event)
            if not evidence or "task_scope_required" not in str(record.get("receipt", {})):
                raise Blocked("WORKER_PRE_DISPATCH_REJECTION_NOT_PROVEN")
            resolution = {
                "step_id": step_id,
                "at": now(),
                "cause": cause,
                "event_sha256": event_sha256,
                "worker_evidence": evidence,
                "previous": copy.deepcopy(record),
            }
            runtime.setdefault("delivery_resolutions", []).append(resolution)
            record.update(
                status="reobserving",
                delivery="not_started",
                elapsed=0,
                receipt={"dispatched": False, "reason": "worker_rejected_before_dispatch"},
            )
            record.pop("armed_at_ms", None)
            atomic_json(out / "state.json", runtime)
            atomic_json(out / "delivery-resolution.json", resolution)
            task.setdefault("delivery_resolutions", []).append(
                {
                    "step_id": step_id,
                    "event_sha256": event_sha256,
                    "cause": cause,
                    "at": now(),
                }
            )

    def revise_unsubmitted(self, task_id, new_spec, new_release, new_authorization, **revision):
        """在明确授权且首次创建尚未派发时修订原任务的本地表单输入。"""
        from .input_revision import revise_unsubmitted

        return revise_unsubmitted(
            self, task_id, new_spec, new_release, new_authorization, **revision
        )

    def detect_abandoned(self):
        """识别失去运行进程的已领取任务，保留异常以供核查而非直接重跑。"""
        from .queue_heartbeat import process_alive

        with self.locked() as state:
            for task in state["tasks"].values():
                if task["status"] == "running":
                    owner_alive = process_alive(task.get("owner"))
                    child_alive = process_alive(task.get("child_pid"))
                    if owner_alive is True and (not task.get("child_pid") or child_alive is True):
                        task["liveness"] = "active"
                        continue
                    task["liveness"] = "orphaned_active" if child_alive is True else "abandoned"
                    task["liveness_observation"] = {
                        "owner_alive": owner_alive,
                        "child_alive": child_alive,
                        "at": now(),
                    }
                    task["status"] = "blocked"
                    result = {
                        "status": "blocked",
                        "block_review": {"state": "mechanical"},
                        "reason": "RUNNER_INTERRUPTED: reconcile before resume",
                        "liveness": task["liveness"],
                    }
                    task["result"] = result
                    task["finished_at"] = now()
                    task.setdefault("first_failure", copy.deepcopy(result))
                    task.setdefault("failures", []).append({"at": now(), "result": result})
                    task["block_scope"] = "global"
                    add_global_block(state, task["id"])

    @staticmethod
    def result_fingerprint(path):
        """读取结果文件版本，减少等待期间重复处理同一结果。"""
        path = Path(path)
        if not path.exists():
            return None
        return path.stat().st_mtime_ns, digest(path.read_text())

    def wait_child(self, process, out, task, *, previous_result):
        """Observe locally; never replay a route, reconnect, or kill a slow product."""
        from .queue_heartbeat import child_observation
        from .queue_snapshot import QueueSnapshot

        stopping_since = None
        snapshots = QueueSnapshot(self.path)
        while process.poll() is None:
            state = snapshots.read()
            current = state["tasks"][task["id"]]
            observation = child_observation(self.root, current)
            if (self.root / "STOP").exists() or state.get("blocking_item"):
                (out / "STOP").touch()
                stopping_since = time.monotonic() if stopping_since is None else stopping_since
                if time.monotonic() - stopping_since >= 5:
                    return {
                        "status": "blocked",
                        "block_review": {"state": "mechanical"},
                        "reason": "QUEUE_STOP_CHILD_STILL_ACTIVE",
                        "liveness": "orphaned_active",
                        "child": observation,
                    }
            age = observation["heartbeat_age_s"]
            heartbeat_deadline = state.get("child_heartbeat_timeout_s")
            if heartbeat_deadline is not None and age is not None and age > heartbeat_deadline:
                (out / "STOP").touch()
                return {
                    "status": "blocked",
                    "block_review": {"state": "mechanical"},
                    "reason": "CHILD_HEARTBEAT_STALE_RECONCILE",
                    "liveness": "orphaned_active",
                    "child": observation,
                }
            # 此处只判断执行进程是否存活，不给章节内容增长另设短期限。
            # 后台生成较慢且心跳正常时，应继续等原任务。
            time.sleep(0.2)
        path = out / "result.json"
        if not path.exists() or self.result_fingerprint(path) == previous_result:
            return {
                "status": "blocked",
                "block_review": {"state": "mechanical"},
                "reason": "PROCESS_EXIT_WITHOUT_FRESH_RESULT",
                "child_exit_code": process.returncode,
            }
        result = json.loads(path.read_text())
        if result.get("status") not in {"completed", "blocked"}:
            return {
                "status": "blocked",
                "block_review": {"state": "mechanical"},
                "reason": "PROCESS_EXIT_INVALID_RESULT",
                "observed_result": result,
                "child_exit_code": process.returncode,
            }
        if result.get("status") == "completed" and process.returncode != 0:
            return {
                "status": "blocked",
                "block_review": {"state": "mechanical"},
                "reason": "PROCESS_EXIT_NONZERO_COMPLETED_RESULT_RECONCILE",
                "observed_result": result,
                "child_exit_code": process.returncode,
            }
        return {**result, "child_exit_code": process.returncode}

    def run(self, session_file="/tmp/runner_session.json"):
        # 运行锁始终由调度进程持有，心跳线程只观察，不接管或修改锁。
        """以单队列运行锁进入主循环，防止两个调度器同时派发同批任务。"""
        from .queue_heartbeat import QueueHeartbeat

        with (self.root / "runner.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.detect_abandoned()
            heartbeat = QueueHeartbeat(self.root).start()
            outcome = "RUNNER_EXCEPTION"
            try:
                with self.locked() as state:
                    parallel = copy.deepcopy(state.get("parallel"))
                if parallel:
                    from .parallel_queue import run_parallel

                    outcome = run_parallel(self, session_file, parallel)
                else:
                    outcome = self._run_loop(session_file)
                return outcome
            finally:
                heartbeat.stop("stopped:" + outcome)

    def execute_task(self, task, session_file, *, task_binding=None):
        """复用原编译、授权和子进程执行路径；并行任务额外携带固定标签租约。"""
        out = self.root / "runs" / task["id"]
        out.mkdir(parents=True, exist_ok=True)
        try:
            verify_release(task["release"])
            if not (out / "plan.json").exists():
                spec = copy.deepcopy(task["spec"])
                if task["baseline_ref"]:
                    baseline = self.baseline(task["baseline_ref"])
                    from .input_preparation import rebind_readonly_baseline

                    before_binding = compile_plan(spec, task["release"])
                    spec = rebind_readonly_baseline(spec, baseline, steps=before_binding["steps"])
                else:
                    from .browser import ExistingSession

                    probe = ExistingSession(spec, session_file, task_binding=task_binding)
                    current_url = probe.preflight()["page_url"]
                    entry = (task_binding or {}).get("entry_url")
                    if entry is not None and entry != current_url:
                        raise Blocked("PARALLEL_TASK_ENTRY_CHANGED_AFTER_CLAIM")
                    project_file = (
                        Path(task["release"]) / "projects" / self.project_id / "project.json"
                    )
                    product_config = (
                        json.loads(project_file.read_text()) if project_file.exists() else {}
                    )
                    if product_config.get("entry_guard"):
                        spec.setdefault("start_url", current_url)
                    else:
                        spec["start_url"] = current_url  # 旧冻结版本保留原启动行为。
                plan = compile_plan(spec, task["release"])
                atomic_json(out / "plan.json", plan)
                auth = {
                    **task["authorization"],
                    "plan_hash": digest(plan),
                    "run_dir": str(out),
                    "create_limit": sum(s["after"] == "created" for s in plan["steps"]),
                }
                atomic_json(out / "authorization.json", auth)
            if task_binding:
                binding = {
                    **task_binding,
                    "plan_hash": digest(json.loads((out / "plan.json").read_text())),
                }
                atomic_json(out / "task-binding.json", binding)
            previous_result = self.result_fingerprint(out / "result.json")
            with (out / "stdout.log").open("a") as log:
                process = subprocess.Popen(
                    [
                        sys.executable,
                        str(Path(task["release"]) / "run.py"),
                        "--plan",
                        str(out / "plan.json"),
                        "--run-dir",
                        str(out),
                        "--authorization",
                        str(out / "authorization.json"),
                        "--session-file",
                        session_file,
                        *(
                            ["--task-binding", str(out / "task-binding.json")]
                            if task_binding
                            else []
                        ),
                    ],
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
                with self.locked() as current:
                    current["tasks"][task["id"]].update(
                        child_pid=process.pid,
                        child_started_epoch=time.time(),
                        liveness="active",
                    )
                result = self.wait_child(process, out, task, previous_result=previous_result)
        except Exception as error:  # noqa: BLE001 - unknown failures must stop safely
            result = {
                "status": "blocked",
                "block_review": {"state": "mechanical"},
                "reason": str(error)[:300],
            }
            atomic_json(out / "queue-error.json", result)
        return result

    def _run_loop(self, session_file):
        """领取并等待当前子任务结束，再接续下一项；空闲期间只读文件。"""
        from .queue_snapshot import QueueSnapshot

        idle_since = None
        snapshots = QueueSnapshot(self.path)
        last_claim_version = None
        while not (self.root / "STOP").exists():
            state = snapshots.read()
            if state["blocking_item"]:
                return "BLOCKED_PRIORITY"
            try:
                task = None
                if snapshots.version != last_claim_version:
                    last_claim_version = snapshots.version
                    task = self.claim(os.getpid())
            except Blocked as error:
                atomic_json(
                    self.root / "integrity-error.json",
                    {"at": now(), "reason": str(error)},
                )
                return "QUEUE_INTEGRITY_BLOCKED"
            if not task:
                if self.awaiting_manual_route(state):
                    time.sleep(0.2)
                    continue
                if state["sealed"] and not any(
                    t["status"] == "running" for t in state["tasks"].values()
                ):
                    return (
                        "FINISHED"
                        if all(t["status"] == "completed" for t in state["tasks"].values())
                        else "FINISHED_WITH_BLOCKED_DEPENDENCIES"
                    )
                if state.get("idle_policy") == "pause_when_unrunnable":
                    idle_since = time.monotonic() if idle_since is None else idle_since
                    if time.monotonic() - idle_since >= 2:
                        from .queue_integrity import diagnose

                        atomic_json(
                            self.root / "idle-report.json",
                            {"at": now(), **diagnose(state)},
                        )
                        return "IDLE_NO_EXECUTABLE_TASKS"
                time.sleep(0.2)  # Stat/STOP checks only while unchanged; no models.
                continue
            idle_since = None
            result = self.execute_task(task, session_file)
            self.finish(task["id"], result)
        return "USER_STOP"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--session-file", default="/tmp/runner_session.json")
    args = parser.parse_args()
    print(TaskQueue(args.root).run(args.session_file), flush=True)
