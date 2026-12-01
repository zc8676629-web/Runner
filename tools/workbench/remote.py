"""将本机保存版本交给已有 Gitee 幂等账本与图片核验流程。"""

import hashlib
import hmac
import re
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import Lock
from urllib.parse import urlencode, urlsplit, urlunsplit

from . import gitee_bug as gitee
from .store import WorkspaceError, bug_assignment, current_time, dump, required_text, same_issue_body

CANCELLED = "已取消"
TODO_STATES = {"待办", "待办的"}
SUBMISSION_STATES = {"todo": ("待办", TODO_STATES), "accepted": ("已验收", {"已验收"})}


def label(value):
    """读取 Gitee 列表中常见的成员和状态显示名。"""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get("name") or value.get("title") or value.get("username") or ""
    return ""


def issue_state_name(issue):
    """读取工作流状态名，保留企业自定义状态。"""
    return label(issue.get("issue_state")) or label(issue.get("issue_state_name"))


def issue_record(config, issue):
    """提取本机清单需要的字段，兼容 Gitee 列表和详情形状。"""
    ident = issue.get("ident")
    if not isinstance(ident, str) or not re.fullmatch(r"[A-Z0-9]+", ident):
        raise WorkspaceError("Gitee 条目没有可核对的编号", 502)
    parent = urlsplit(config["parentUrl"])
    return {
        "id": gitee.positive(issue.get("id"), "工作项 ID"),
        "number": ident,
        "url": urlunsplit(
            (parent.scheme, parent.netloc, parent.path, urlencode({"issue": ident}), "")
        ),
        "title": issue.get("title") or "",
        "body": issue.get("description") or "",
        "state": issue_state_name(issue)
        or label(issue.get("state"))
        or str(gitee.response_id(issue, "issue_state") or ""),
        "state_id": gitee.response_id(issue, "issue_state"),
        "issue_type_id": gitee.response_id(issue, "issue_type"),
        "assignee": label(issue.get("assignee"))
        or label(issue.get("assignee_name"))
        or str(gitee.response_id(issue, "assignee") or ""),
        "priority": issue.get("priority"),
        "remote_updated": issue.get("updated_at"),
        "in_parent": True,
    }


def issue_category(issue):
    """兼容 Gitee 列表和详情中的分类字段。"""
    kind = issue.get("issue_type")
    return issue.get("category") or (kind.get("category") if isinstance(kind, dict) else None)


class CapturingClient:
    """从已有的提交回读提取详情，避免成功后再查一遍。"""

    def __init__(self, client):
        self.client = client
        self.detail = None

    def api(self, method, path, *args, **kwargs):
        """转发已受约束的官方 API 调用，并留用最后一次工作项详情。"""
        status, data = self.client.api(method, path, *args, **kwargs)
        if method == "GET" and re.fullmatch(r"/issues/[0-9]+", path):
            self.detail = data
        return status, data

    def image(self, url):
        """核验允许的 Gitee 图片。"""
        return self.client.image(url)


class GiteeWorkspace:
    """项目绑定、父项子 Bug 同步、冻结版本提交和回查。"""

    def __init__(self, store, client_factory=gitee.Client):
        self.store = store
        self.client_factory = client_factory
        self._confirmation_key = secrets.token_bytes(32)
        self._issue_write_lock = Lock()

    def config(self, project):
        """读取项目自己的已核验绑定。"""
        config = self.store.project(project)["config"]
        if not config:
            raise WorkspaceError("请先在项目设置绑定 Gitee 父项")
        return gitee.normalize_config(config)

    def parent(self, client, config):
        """用 Gitee 父项内部 ID 消除同名或跨项目歧义。"""
        ident = gitee.parent_ident(config)
        _, parent = client.api("GET", f"/issues/{ident}?qt=ident")
        if (
            parent.get("ident") != ident
            or gitee.response_id(parent, "program") != config["programId"]
        ):
            raise WorkspaceError("父项编号或所属 Gitee 项目与设置不符")
        return gitee.positive(parent.get("id"), "父项内部 ID")

    def resolve_target(self, project, payload):
        """从父项只读识别 Gitee 项目和可选 Bug 类型。"""
        self.store.project(project)
        config = gitee.normalize_connection(payload)
        client = self.client_factory(config)
        ident = gitee.parent_ident(config)
        _, parent = client.api("GET", f"/issues/{ident}?qt=ident")
        if parent.get("ident") != ident:
            raise WorkspaceError("Gitee 返回的父项编号不符")
        if not gitee.response_id(parent, "program"):
            raise WorkspaceError(f"父项 {ident} 未关联 Gitee 项目。请在 Gitee 中关联项目，或使用已关联项目的父项链接。")
        program = gitee.positive(gitee.response_id(parent, "program"), "Gitee 项目 ID")
        types = gitee.list_all(
            client, f"/issue_types/program_issue_types?program_id={program}&category=bug"
        )
        return {
            "programId": program,
            "parentTitle": parent.get("title") or ident,
            "types": [
                {"id": row["id"], "name": label(row) or str(row["id"])}
                for row in types
                if row.get("category", "bug") == "bug"
            ],
        }

    def bind(self, project, payload):
        """只读核对父项和缺陷类型，再写工作台本机配置。"""
        self.store.project(project)
        config = gitee.normalize_config(payload)
        client = self.client_factory(config)
        self.parent(client, config)
        types = gitee.list_all(
            client,
            f"/issue_types/program_issue_types?program_id={config['programId']}&category=bug",
        )
        if not any(
            row["id"] == config["issueTypeId"] and row.get("category", "bug") == "bug"
            for row in types
        ):
            raise WorkspaceError("该 Gitee 项目没有指定的 Bug 类型")
        return self.store.bind_config(project, config)

    def members(self, project):
        """只读返回当前项目可领取 Bug 的成员。"""
        config = self.config(project)
        client = self.client_factory(config)
        items = gitee.list_all(client, f"/programs/{config['programId']}/members")
        result = []
        for row in items:
            user_id = gitee.response_id(row, "user") or row["id"]
            name = label(row.get("user")) or label(row) or str(user_id)
            result.append({"id": str(user_id), "name": name})
        return result

    def sync(self, project):
        """同步并返回当前项目的 Bug 缓存。"""
        self.sync_with_report(project)
        return self.store.issues(project)

    def sync_with_report(self, project):
        """同步指定父项的 Bug、状态与评论，并返回同步结果。"""
        config = self.config(project)
        prior = {item["id"]: item for item in self.store.issues(project)}
        client = self.client_factory(config)
        parent_id = self.parent(client, config)
        items = gitee.list_all(client, f"/issues/{parent_id}/children")
        types = gitee.list_all(
            client,
            f"/issue_types/program_issue_types?program_id={config['programId']}&category=bug",
        )
        bug_types = {row["id"] for row in types if row.get("category", "bug") == "bug"}

        def read_record(row):
            category = issue_category(row)
            kind = gitee.response_id(row, "issue_type")
            is_bug = category == "bug" or (category is None and kind in bug_types)
            state = issue_state_name(row)
            stamp = row.get("updated_at")
            has_description = "description" in row
            if is_bug and state and not has_description:
                known = prior.get(row["id"])
                if known and stamp and known["remote_updated"] == stamp:
                    return {
                        key: value
                        for key, value in {
                            **known,
                            "state": state,
                            "state_id": gitee.response_id(row, "issue_state"),
                            "issue_type_id": kind or known.get("issue_type_id"),
                            "in_parent": True,
                        }.items()
                        if key not in {"tracking", "description_draft", "list_number", "comments"}
                    }
            if (category is None and kind is None) or (is_bug and (not has_description or not state)):
                _, row = client.api("GET", f"/issues/{row['id']}")
                category = issue_category(row)
                kind = gitee.response_id(row, "issue_type")
            if category == "bug" or (category is None and kind in bug_types):
                return issue_record(config, row)
            return None

        def prepare_row(row):
            record = read_record(row)
            if record is None:
                return None
            try:
                return record, self._issue_comments(client, record["id"])
            except gitee.BugError:
                return record, None

        with ThreadPoolExecutor(max_workers=3) as pool:
            bugs = [item for item in pool.map(prepare_row, items) if item is not None]
        return self.store.sync_issues(project, config, bugs, prior)

    def _issue_target(self, project, issue_id):
        previous = next(
            (item for item in self.store.issues(project) if item["id"] == issue_id), None
        )
        if previous is None:
            raise WorkspaceError("请先同步当前项目的 Gitee 清单", 404)
        config = self.config(project)
        client = self.client_factory(config)
        parent_id = self.parent(client, config)
        return previous, config, client, parent_id

    @staticmethod
    def _read_bound_issue(client, config, previous, parent_id):
        _, raw = client.api("GET", f"/issues/{previous['id']}")
        if (
            raw.get("id") != previous["id"]
            or raw.get("ident") != previous["number"]
            or gitee.response_id(raw, "parent") != parent_id
            or gitee.response_id(raw, "program") != config["programId"]
        ):
            raise WorkspaceError("该工作项已不属于当前父项，请重新同步", 409)
        return raw

    def _cache_issue(self, project, config, previous, record, *, advance_state_revision=None):
        with self.store.connection(write=True) as db:
            if self.store.project_row(db, project)["config"] != config:
                raise WorkspaceError("Gitee 绑定已修改，请重新同步", 409)
            self.store.upsert_issue(db, project, record)
            if advance_state_revision:
                self.store.advance_issue_state(
                    db, project, previous["id"], advance_state_revision, record["state_id"]
                )
            return self.store.issue_row(db, project, previous["id"])

    def get_issue(self, project, issue_id):
        """补齐指定条目的最新正文、状态和负责人。"""
        previous, config, client, parent_id = self._issue_target(project, issue_id)
        raw = self._read_bound_issue(client, config, previous, parent_id)
        return self._cache_issue(project, config, previous, issue_record(config, raw))

    @staticmethod
    def _issue_comments(client, issue_id):
        notes = gitee.list_all(client, f"/issues/{issue_id}/notes?sort=created_at&direction=asc")
        return [
            {
                "id": note["id"],
                "author": label(note.get("author")),
                "body": note.get("content") or "",
                "created_at": note.get("created_at"),
            }
            for note in notes
        ]

    def refresh_details(self, project):
        """只读回查当前项目已同步的 Bug 正文和评论，单条失败保留其缓存。"""
        config = self.config(project)
        issues = [
            issue for issue in self.store.issues(project) if issue.get("in_parent") is not False
        ]
        if not issues:
            return {"checked": [], "failed": [], "new_comments": 0}
        client = self.client_factory(config)
        parent_id = self.parent(client, config)

        def refresh(previous):
            issue_id = previous["id"]
            try:
                raw = self._read_bound_issue(client, config, previous, parent_id)
                comments = self._issue_comments(client, issue_id)
                return previous, issue_record(config, raw), comments
            except (gitee.BugError, WorkspaceError):
                return previous, None, []

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(refresh, issues))
        return self.store.cache_issue_details(project, config, results)

    @staticmethod
    def _check_bug_type(client, config, raw):
        category = issue_category(raw)
        if category == "bug":
            return
        kind = gitee.response_id(raw, "issue_type")
        if category is None and kind == config["issueTypeId"]:
            return
        if category is None and kind:
            types = gitee.list_all(
                client,
                f"/issue_types/program_issue_types?program_id={config['programId']}&category=bug",
            )
            if any(row["id"] == kind and row.get("category", "bug") == "bug" for row in types):
                return
        raise WorkspaceError("该工作项当前不是此项目的 Bug", 409)

    def push_issue_description(self, project, issue_id, base_body, body):
        """保留单独更新描述的入口。"""
        return self.push_issue_changes(project, issue_id, {"base_body": base_body, "body": body})

    @staticmethod
    def _issue_states(client, issue_id):
        _, payload = client.api("GET", f"/issues/{issue_id}/issue_states")
        states = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(states, list):
            raise WorkspaceError("无法核对该 Bug 当前可切换的 Gitee 状态", 502)
        return GiteeWorkspace._state_options(states)

    @staticmethod
    def _state_options(states):
        options = []
        for state in states:
            name = label(state)
            if not isinstance(state, dict) or not name:
                raise WorkspaceError("Gitee 返回了无法识别的状态", 502)
            options.append({"id": gitee.positive(state.get("id"), "状态 ID"), "label": name})
        return options

    def issue_states(self, project, issue_id):
        """读取该 Bug 类型的状态目录，具体流转权限在推送时核对。"""
        issue = self.store.issue(project, issue_id)
        config = self.config(project)
        kind = gitee.positive(issue.get("issue_type_id") or config["issueTypeId"], "Bug 类型 ID")
        client = self.client_factory(config)
        return {"issue": issue, "states": self._issue_type_states(client, kind)}

    def _issue_type_states(self, client, kind):
        return self._state_options(gitee.list_all(client, f"/issue_types/{kind}/issue_states"))

    def _write_issue_changes(
        self, project, config, previous, client, parent_id, changes, *, advance_state_revision=None
    ):
        if self.store.project(project)["config"] != config:
            raise WorkspaceError("Gitee 绑定已修改，请重新核对推送对象", 409)
        path = f"/issues/{previous['id']}"
        target = changes.get("issue_state_id")
        write_error = None
        try:
            if target is not None:
                client.api(
                    "PUT",
                    path,
                    raw=urlencode({k: "" if v is None else v for k, v in changes.items()}).encode("ascii"),
                    content_type="application/x-www-form-urlencoded",
                )
            else:
                client.api("PUT", path, payload=changes)
        except gitee.BugError as error:
            write_error = error
        try:
            latest = self._read_bound_issue(client, config, previous, parent_id)
        except (WorkspaceError, gitee.BugError) as error:
            raise WorkspaceError("推送结果待核对，请先点“回查详情”", 502) from error
        record = issue_record(config, latest)
        state_verified = target is None or record["state_id"] == target
        body_verified = "description" not in changes or same_issue_body(
            record["body"], changes["description"]
        )
        if "assignee_id" in changes and (
            ("assignee_id" not in latest and "assignee" not in latest)
            or ("assignee_id" not in latest and latest.get("assignee") is not None
                and not isinstance(latest.get("assignee"), dict))
            or gitee.response_id(latest, "assignee") != changes["assignee_id"]
            or latest.get("priority") != changes["priority"]
        ):
            raise WorkspaceError("Gitee 尚未确认所选负责人和优先级，请回查详情", 409) from write_error
        result = self._cache_issue(
            project,
            config,
            previous,
            record,
            advance_state_revision=advance_state_revision if state_verified else None,
        )
        if not (body_verified and state_verified):
            if isinstance(write_error, gitee.HttpFailure) and write_error.status in {401, 403}:
                raise WorkspaceError("Gitee 拒绝更新，请检查工作项权限", 403) from write_error
            raise WorkspaceError("Gitee 尚未确认更新，请先点“回查详情”", 409) from write_error
        return result

    def push_issue_changes(
        self, project, issue_id, draft, *, state_id=None, base_state_id=None, state_revision=None, assignment=None
    ):
        """将确认的正文和状态改动合并推送，再只读回查结果。"""
        if draft:
            body = required_text(draft["body"], "描述", 200000)
            if not isinstance(draft["base_body"], str) or len(draft["base_body"]) > 200000:
                raise WorkspaceError("请先读取要编辑的 Gitee 原文")
        if state_id is not None:
            state_id = gitee.positive(state_id, "目标状态 ID")
            base_state_id = gitee.positive(base_state_id, "原状态 ID")

        with self._issue_write_lock:
            if state_revision is not None:
                pending = self.store.issue(project, issue_id)["state_draft"]
                if not pending or pending["revision"] != state_revision:
                    raise WorkspaceError("待推送状态已变化，请核对当前保存版本", 409)
                base_state_id = pending["base"]
            previous, config, client, parent_id = self._issue_target(project, issue_id)
            raw = self._read_bound_issue(client, config, previous, parent_id)
            self._check_bug_type(client, config, raw)
            current = issue_record(config, raw)
            changes = {}
            if draft and not same_issue_body(current["body"], body):
                if not same_issue_body(current["body"], draft["base_body"]):
                    raise WorkspaceError("Gitee 正文已有变化。请回查详情后合并再推送", 409)
                gitee.validate_description(body)
                if "runner-asset:" in body:
                    raise WorkspaceError("描述中的本机图片需要先换成 Gitee 图片链接")
                changes["description"] = body
            if state_id is not None and current["state_id"] != state_id:
                if current["state_id"] != base_state_id:
                    self._cache_issue(project, config, previous, current)
                    raise WorkspaceError("Gitee 状态已有变化，请重新选择状态", 409)
                options = self._issue_states(client, issue_id)
                if state_id not in {state["id"] for state in options}:
                    todo = [
                        option["id"] for option in options if option["label"].strip() in TODO_STATES
                    ]
                    kind = current["issue_type_id"] or config["issueTypeId"]
                    if (
                        current["state"].strip() != "已修复"
                        or len(todo) != 1
                        or state_id
                        not in {state["id"] for state in self._issue_type_states(client, kind)}
                    ):
                        raise WorkspaceError("Gitee 当前流程不允许切换到该状态，请重新选择", 409)
                    intermediate = self._write_issue_changes(
                        project,
                        config,
                        previous,
                        client,
                        parent_id,
                        {"issue_state_id": todo[0]},
                        advance_state_revision=state_revision,
                    )
                    if state_id not in {
                        state["id"] for state in self._issue_states(client, issue_id)
                    }:
                        raise WorkspaceError(
                            "Gitee 已切到「待办」，当前流程仍禁止切到目标状态", 409
                        )
                    # 正文只随最终状态提交，并再次检查中转期间的远端编辑。
                    if "description" in changes and not same_issue_body(
                        intermediate["body"], current["body"]
                    ):
                        raise WorkspaceError(
                            "Gitee 已切到「待办」，正文已有变化，请合并后重试", 409
                        )
                changes["issue_state_id"] = state_id
            if assignment:
                changes["assignee_id"] = (
                    None if assignment["assignee"] == "none" else int(assignment["assignee"])
                )
                changes["priority"] = assignment["priority"]
            if not changes:
                return self._cache_issue(project, config, previous, current)
            return self._write_issue_changes(project, config, previous, client, parent_id, changes)

    def cancel_issue(self, project, issue_id, *, base_state_id=None):
        """按当前工作流取消 Bug，回读确认后才更新本机状态。"""
        with self._issue_write_lock:
            previous, config, client, parent_id = self._issue_target(project, issue_id)
            raw = self._read_bound_issue(client, config, previous, parent_id)
            self._check_bug_type(client, config, raw)
            record = issue_record(config, raw)
            if record["state"].strip() == CANCELLED:
                return self._cache_issue(project, config, previous, record)
            if base_state_id is not None and record["state_id"] != base_state_id:
                self._cache_issue(project, config, previous, record)
                raise WorkspaceError("Gitee 状态已有变化，请重新确认取消对象", 409)

            path = f"/issues/{issue_id}"
            matches = [
                state
                for state in self._issue_states(client, issue_id)
                if state["label"].strip() == CANCELLED
            ]
            if len(matches) != 1:
                raise WorkspaceError("Gitee 当前流程没有可用的“已取消”状态", 409)
            target = gitee.positive(matches[0].get("id"), "已取消状态 ID")
            if self.store.project(project)["config"] != config:
                raise WorkspaceError("Gitee 绑定已修改，请重新确认取消对象", 409)

            write_error = None
            try:
                client.api(
                    "PUT",
                    path,
                    raw=urlencode({"issue_state_id": target}).encode("ascii"),
                    content_type="application/x-www-form-urlencoded",
                )
            except gitee.BugError as error:
                # 写响应丢失或为空时只读回查，避免重发状态变更。
                write_error = error
            try:
                latest = self._read_bound_issue(client, config, previous, parent_id)
            except (WorkspaceError, gitee.BugError) as error:
                raise WorkspaceError("取消结果待确认，请先点“回查详情”", 502) from error
            result = issue_record(config, latest)
            if gitee.response_id(latest, "issue_state") != target:
                if isinstance(write_error, gitee.HttpFailure) and write_error.status in {401, 403}:
                    raise WorkspaceError("Gitee 拒绝取消，请检查工作项权限", 403) from write_error
                raise WorkspaceError("Gitee 尚未确认已取消，请先点“回查详情”", 409) from write_error
            result["state"] = CANCELLED
            return self._cache_issue(project, config, previous, result)

    def submission_snapshot(self, project, bug, revision, assignment, reference_version=None):
        """使用保存的正文，将本次选择放进提交快照。"""
        item = self.store.check_saved(project, bug, revision, reference_version=reference_version)
        config = self.config(project)
        fields = item["draft"] if assignment is None else assignment
        draft = {**item["draft"], **bug_assignment(fields, required=True)}
        return item, draft, config

    def _submission_state(self, config, choice):
        if choice is None:
            return None
        if not isinstance(choice, str) or choice not in SUBMISSION_STATES:
            raise WorkspaceError("提交状态请选择「待办」或「已验收」")
        name, labels = SUBMISSION_STATES[choice]
        client = self.client_factory(config)
        states = self._issue_type_states(client, config["issueTypeId"])
        matches = [state for state in states if state["label"].strip() in labels]
        if len(matches) != 1:
            raise WorkspaceError(f"当前 Gitee Bug 类型无法唯一匹配「{name}」状态", 409)
        return matches[0]

    def preview(
        self, project, bug, revision, *, assignment=None, reference_version=None, submission_state=None
    ):
        """生成绑定保存版本、提交选项和目标的短时确认凭证。"""
        item, draft, config = self.submission_snapshot(
            project, bug, revision, assignment, reference_version
        )
        gitee.validate_description(draft["body"], allow_image_sources=True)
        # Markdown 用尖括号表示独立链接，编辑器保存正文时也会生成这种写法。
        for number, line in enumerate(draft["body"].splitlines(), start=1):
            token = re.fullmatch(r"\s*(?:\d+\.\s*)?<([^<>]+)>\s*", line)
            if token and not re.fullmatch(r"https?://[^\s<>]+", token[1], re.I):
                raise WorkspaceError(f"正文第 {number} 行仍有模板提示，请补齐或删去后保存")
        images = self.store.images_for(project, draft["body"])
        state = self._submission_state(config, submission_state)
        current = int(time.time())
        return {
            "title": draft["title"],
            "parent": config["parentUrl"],
            "assignee": draft["assignee"],
            "priority": draft["priority"],
            "submission_state": state,
            "image_count": len(images),
            "revision": revision,
            "confirmation": f"{current}.{self.signature(item, draft, config, current, state)}",
        }

    def signature(self, item, draft, config, moment, state=None):
        """确认凭证覆盖当前稿、项目配置与签发时间。"""
        material = dump([item["id"], item["project"], item["revision"], draft, config, moment, state])
        return hmac.new(self._confirmation_key, material.encode(), hashlib.sha256).hexdigest()

    def submit(
        self, project, bug, revision, confirmation, *, approval_source, assignment=None,
        submission_state=None,
    ):
        """由明确确认触发一次提交，复用冻结、图片校验、建单与回读。"""
        item, draft, config = self.submission_snapshot(project, bug, revision, assignment)
        state = self._submission_state(config, submission_state)
        parts = confirmation.split(".") if isinstance(confirmation, str) else []
        if (
            len(parts) != 2
            or not parts[0].isdigit()
            or len(parts[0]) > 12
            or not 0 <= time.time() - int(parts[0]) < 600
            or not hmac.compare_digest(
                parts[1], self.signature(item, draft, config, int(parts[0]), state)
            )
        ):
            raise WorkspaceError("提交确认与保存版本不匹配，请重新确认", 409)

        client = CapturingClient(self.client_factory(config))
        images = self.store.images_for(project, draft["body"])
        for image in images:
            if "url" in image:
                image["sha256"] = gitee.sha(client.image(image["url"]))

        base = self.store.directory / "submissions" / bug
        staging = base / secrets.token_hex(8)
        staging.mkdir(parents=True, mode=0o700)
        # 同一工作台下共用指纹账本，换草稿 ID 也不能绕过重复提交校验。
        frozen_config = {**config, "issueStateId": state["id"]} if state else config
        config_key = gitee.sha(dump(frozen_config).encode())
        config_file = self.store.directory / "submissions" / f"{project}-{config_key}.json"
        gitee.save(config_file, frozen_config)
        for name, value in (
            ("title.txt", draft["title"]),
            ("body.md", draft["body"]),
            ("images.json", dump(images)),
        ):
            (staging / name).write_text(value, encoding="utf-8")
        run = staging / "run"
        prepared = gitee.prepare(
            config_file,
            staging / "title.txt",
            staging / "body.md",
            staging / "images.json",
            run,
            draft["assignee"],
            draft["priority"],
            approval_source,
            state_after_create=state is not None,
        )
        approval = staging / "approval.json"
        gitee.save(
            approval,
            {
                "schemaVersion": 1,
                "approvedBy": "user",
                "remoteWriteAuthorized": True,
                "manifestSha256": prepared["manifestSha256"],
                "bodySha256": prepared["bodySha256"],
                "approvedAt": current_time(),
                "conversationId": f"runner-workbench:{bug}:{revision}",
                "evidence": approval_source,
                "secondaryConfirmationRequired": False,
            },
        )
        self.store.claim(project, bug, revision, run, config, item["draft"])
        try:
            gitee.submit(
                run, approval, execute=True, client=client, set_created_state=self._set_created_state
            )
            record = issue_record(config, client.detail)
            self.store.set_submission(project, bug, "verified", issue=record)
        except (gitee.BugError, OSError, ValueError, TypeError, AttributeError) as error:
            if not (run / "submission.json").is_file():
                with self.store.connection(write=True) as db:
                    db.execute("DELETE FROM submissions WHERE bug=?", (bug,))
                raise
            self.store.set_submission(project, bug, "unverified", error=self.error_message(error))
        return self.store.bug(project, bug)

    def _set_created_state(self, run, client, verified_bug, target):
        """仅在当前工作流允许时，将已经核对的新建 Bug 切到所选状态。"""
        issue_id = verified_bug["issueId"]
        if target not in {state["id"] for state in self._issue_states(client, issue_id)}:
            raise gitee.BugError(
                f"已创建 {verified_bug['issueIdent']}，Gitee 工作流不允许切换到所选状态"
            )
        try:
            gitee.mutate_once(
                run, "set-created-state", client, f"/issues/{issue_id}",
                raw=urlencode({"issue_state_id": target}).encode("ascii"),
                content_type="application/x-www-form-urlencoded", method="PUT",
            )
        except gitee.BugError:
            # 超时可能发生在 Gitee 写入后，仍用同一 ID 只读确认最终状态。
            pass

    @staticmethod
    def error_message(error):
        """仅返回面向使用者的提交错误，避免展示本地路径。"""
        message = str(error) if isinstance(error, gitee.BugError) else "回读或本地回执保存未完成"
        return re.sub(r"：/.+$", "", message)

    def reconcile(self, project, bug):
        """用已知 ID 或父项下唯一匹配的本次新建条目只读核查。"""
        recorded = self.store.submission(project, bug)
        run = Path(recorded["folder"])
        path = run / "create-receipt.json"
        if not path.is_file():
            raise WorkspaceError("还没有可回查的创建回执，图片或建单前步骤需先核查", 409)
        config = gitee.read_json(run / "manifest.json")["config"]
        client = CapturingClient(self.client_factory(config))
        receipt = gitee.read_json(path)
        if not receipt.get("issueId"):
            self.match_unknown(run, config, client, path, receipt)
        try:
            gitee.verify_run(run, client=client)
            record = issue_record(config, client.detail)
            self.store.set_submission(project, bug, "verified", issue=record)
        except (gitee.BugError, OSError, ValueError, TypeError, AttributeError) as error:
            if recorded["phase"] != "verified":
                self.store.set_submission(
                    project, bug, "unverified", error=self.error_message(error)
                )
            raise
        return self.store.bug(project, bug)

    def match_unknown(self, run, config, client, path, receipt):
        """只关联父项下唯一且与本次已发送内容完全一致的新增工作项。"""
        original = gitee.read_json(run / "create-request.json")
        if gitee.sha(gitee.request_bytes(original)) != receipt.get("requestSha256"):
            raise WorkspaceError("原提交与回执不一致，无法自动关联", 409)
        parent = self.parent(client, config)
        items = gitee.list_all(client, f"/issues/{parent}/children")
        earliest = datetime.fromisoformat(receipt["startedAt"]) - timedelta(seconds=2)
        matches = []
        for item in items:
            if item.get("title") != original["title"]:
                continue
            _, raw = client.api("GET", f"/issues/{item['id']}")
            try:
                created = datetime.fromisoformat(raw.get("created_at") or "")
            except (TypeError, ValueError):
                continue
            if created.tzinfo is None or created < earliest:
                continue
            fields = ("program", "issue_type", "parent", "assignee")
            if any(gitee.response_id(raw, key) != original[key + "_id"] for key in fields):
                continue
            if any(raw.get(key) != original[key] for key in ("title", "description", "priority")):
                continue
            if raw.get("id") == item["id"]:
                matches.append(issue_record(config, raw))
        if len(matches) != 1:
            raise WorkspaceError("父项下没有可回查的唯一匹配项，原提交记录已保留", 409)
        issue = matches[0]
        gitee.save(path, {**receipt, "issueId": issue["id"], "issueIdent": issue["number"]})
