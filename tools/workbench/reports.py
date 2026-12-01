"""从工作台当前项目或已绑定的 Gitee 父项生成并保存测试报告。"""

import json
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from types import SimpleNamespace
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import documents
from . import gitee_bug as gitee
from .casebooks import inline_scripts
from .reporting.scripts import collect_gitee, render_report
from .store import WorkspaceError, required_text

PRIORITIES = ("P0", "P1", "P2", "P3")


def saved_report(item):
    """读取平台保存的报告概览和已确认测试信息。"""
    if not item["content"]:
        return {}
    return json.loads(inline_scripts(item["content"])["report-data"])


def project_casebook(store, project):
    """读取当前项目保存的用例表，历史 HTML 和平台文档共用同一入口。"""
    try:
        item = documents.current(store, project, "cases")
    except WorkspaceError:
        return None
    if not item["content"]:
        return None
    return json.loads(inline_scripts(item["content"])["workbench-data"])


def case_counts(book):
    """统计用例页的通过和未通过，忽略未标记用例及回收站。"""
    if book is None:
        return None
    results = [case.get("result") for case in book["cases"]]
    return {"passed": results.count("pass"), "failed": results.count("fail")}


def case_groups(data):
    """按用例表统计各组覆盖范围。"""
    if not data:
        return []
    cases = defaultdict(list)
    for case in data["cases"]:
        if isinstance(case, dict) and isinstance(case.get("groupId"), str):
            cases[case["groupId"]].append(case)
    return [
        {
            "title": group["title"],
            "total": len(rows),
            "smoke": sum(case.get("scope") == "smoke" for case in rows),
            "priorities": {
                key: sum(case.get("priority") == key for case in rows) for key in PRIORITIES
            },
        }
        for group in data["groups"]
        if isinstance(group, dict)
        and isinstance(group.get("title"), str)
        and (rows := cases.get(group.get("id")))
    ]


def test_context(payload):
    """核验用户在报告表单确认过的功能、周期、时区和执行数量。"""
    context = payload.get("context")
    if not isinstance(context, dict) or context.get("confirmed") is not True:
        raise WorkspaceError("请确认本轮测试功能和周期")
    features = context.get("features")
    if not isinstance(features, list) or not 1 <= len(features) <= 100:
        raise WorkspaceError("请填写本轮测试功能")
    features = list(dict.fromkeys(required_text(value, "测试功能", 250) for value in features))
    period = context.get("period")
    if not isinstance(period, dict) or not all(
        isinstance(period.get(key), str) and len(period[key]) <= 40 for key in ("start", "end")
    ):
        raise WorkspaceError("请填写完整的测试起止时间")
    execution = context.get("execution")
    if not isinstance(execution, dict):
        raise WorkspaceError("请核对本轮用例执行数量")
    batch = execution.get("batch")
    if batch is not None and (not isinstance(batch, str) or len(batch) > 64):
        raise WorkspaceError("请重新选择报告关联的执行批次")
    fields = execution.get("caseFields")
    if fields is not None and (
        not isinstance(fields, list) or any(key not in ("passed", "failed") for key in fields)
        or (batch and fields)
    ):
        raise WorkspaceError("请选择有效的用例统计来源")
    result = {
        "confirmed": True,
        "features": features,
        "featureSource": "工作台确认的测试范围",
        "period": {key: period[key] for key in ("start", "end")},
        "datePrecision": context.get("datePrecision", "minute"),
        "execution": {
            "passed": execution.get("passed"),
            "failed": execution.get("failed"),
            "source": "本轮在工作台确认的执行统计",
            **({"batch": batch} if batch else {}),
            **({"caseFields": fields} if fields is not None else {}),
        },
    }
    try:
        render_report.test_context_panel(result)
    except (ValueError, TypeError) as error:
        raise WorkspaceError("请核对测试周期、日期精度和通过／未通过数量") from error
    return result


def timezone_name(value):
    """验证浏览器提供的时区，沿用该时区展示报告日期。"""
    if not isinstance(value, str) or len(value) > 100:
        raise WorkspaceError("无法识别报告时区")
    try:
        ZoneInfo(value)
    except (ValueError, ZoneInfoNotFoundError) as error:
        raise WorkspaceError("无法识别报告时区") from error
    return value


def verify_parent(record, config, *, check_program=True):
    """在读取子项前核对父项编号和 Gitee 所属项目。"""
    if (
        not isinstance(record, dict)
        or record.get("ident") != gitee.parent_ident(config)
        or (check_program and gitee.response_id(record, "program") != config["programId"])
        or not record.get("created_at")
    ):
        raise WorkspaceError("Gitee 父项与当前项目不符，或缺少创建时间", 409)
    return record


def collect(client, config, work, image_fetch, *, check_program=True, image_filter=None):
    """复用 Skill 采集器的分页和条目校验，并将 API 限制为已绑定企业的 GET。"""
    enterprise = config["enterpriseId"]
    prefix = f"https://api.gitee.com/enterprises/{enterprise}"

    def fetch(url, _token):
        if not url.startswith(prefix + "/"):
            raise WorkspaceError("报告采集请求超出当前 Gitee 企业")
        path = url[len(prefix) :]
        _, result = client.api("GET", path)
        if path.endswith("?qt=ident"):
            verify_parent(result, config, check_program=check_program)
        return result

    return collect_gitee.collect(
        config["parentUrl"],
        enterprise,
        None,
        work,
        fetch=fetch,
        image_fetch=image_fetch,
        image_filter=image_filter,
    )


def optimization_config(config, url):
    """待优化项可留空，填写时校验其属于当前项目的同一 Gitee 企业。"""
    if url is None or isinstance(url, str) and not url.strip():
        return None
    if not isinstance(url, str):
        raise WorkspaceError("待优化项 Gitee 父链接无效")
    if not config["parentUrl"]:
        raise WorkspaceError("使用待优化项父链接前，请先绑定 Gitee。")
    candidate = gitee.normalize_config({**config, "parentUrl": url.strip()})
    if (
        gitee.parent_ident(candidate) == gitee.parent_ident(config)
        or render_report.parent_identity(candidate["parentUrl"])[1:3]
        != render_report.parent_identity(config["parentUrl"])[1:3]
    ):
        raise WorkspaceError("待优化项必须是本企业内不同于 Bug 的父项")
    return candidate


class ReportBuilder:
    """为报告表单提供项目数据，每项目只运行一次生成，成功后再发布。"""

    def __init__(self, store, remote, read_case_results=None):
        self.store = store
        self.remote = remote
        self.read_case_results = read_case_results
        self.lock = Lock()
        self.running = set()

    def config(self, project):
        """无远端绑定时使用本工作台的项目数据。"""
        if not self.store.project(project)["config"]:
            return {"parentUrl": ""}
        return self.remote.config(project)

    def local_bugs(self, project):
        """读取当前项目已保存、未放弃的缺陷，保留项目内截图引用。"""
        parent = self.store.project(project)
        bugs = []
        images = {}
        for row in self.store.bugs(project):
            draft = row["draft"]
            if not row["saved"] or row["declined"] or not draft["title"].strip():
                continue
            number = row["number"]
            tokens = list(dict.fromkeys(
                span["token"] for span in gitee.image_spans(draft["body"])
                if span["token"].startswith("runner-asset:")
            ))
            for token in tokens:
                path, _ = self.store.asset(project, token.removeprefix("runner-asset:"))
                images[token] = str(path)
            bugs.append({
                "id": row["id"],
                "ident": f"BUG{number}" if number is not None else row["id"].replace("-", ""),
                "parent_id": project,
                "title": draft["title"],
                "description": draft["body"],
                "issue_type": {"title": "缺陷", "category": "bug"},
                "issue_state": {
                    "title": "已提交" if row["phase"] == "verified"
                    else "待核对" if row["needs_review"] or row["phase"] else "草稿"
                },
                "priority_human": f"P{draft['priority']}" if draft.get("priority") is not None else None,
                "image_urls": tokens,
            })
        return {
            "sourceType": "workbench",
            "sourceUrl": "",
            "parent": {"id": project, "ident": project, "title": parent["name"]},
            "metadata": {"complete": True},
            "pagination": {"totalChildren": len(bugs), "listedChildren": len(bugs)},
            "readAudit": {"methods": []},
            "bugs": bugs,
            "imageMap": images,
        }

    def options(self, project, *, prepare=False):
        """表单打开时读取候选范围；仅在明确准备新报告时查询父项日期。"""
        item = documents.current(self.store, project, "reports")
        config = self.config(project)
        old = saved_report(item)
        settings = self.settings(project, config)
        book = project_casebook(self.store, project)
        data = {
            "caseCounts": case_counts(book),
            "revision": item["revision"],
            "bugParentUrl": config["parentUrl"],
            "optimizationParentUrl": settings.get(
                "optimizationParentUrl", old.get("optimizationSourceUrl") or ""
            ),
            "featureOptions": list(
                dict.fromkeys(row["title"] for row in case_groups(book))
            ),
            "context": settings.get("context") or old.get("testContext"),
            "bugCount": old.get("bugCount"),
            "optimizationCount": old.get("optimizationCount"),
        }
        if prepare and config["parentUrl"]:
            client = self.remote.client_factory(config)
            ident = gitee.parent_ident(config)
            _, parent = client.api("GET", f"/issues/{ident}?qt=ident")
            verified = verify_parent(parent, config)
            data["suggestedStart"] = verified["created_at"]
        return data

    def settings(self, project, config):
        """当前项目换绑后，旧设置须经人工重新核对。"""
        settings = self.store.report_settings(project)
        return settings if settings.get("bugParentUrl") == config["parentUrl"] else {}

    def save_settings(self, project, payload):
        """保存报告配置，供之后的生成按钮直接复用。"""
        config = self.config(project)
        optimization = optimization_config(config, payload.get("optimizationParentUrl"))
        context = self.execution_context(project, test_context(payload))
        self.store.save_report_settings(
            project,
            {
                "bugParentUrl": config["parentUrl"],
                "optimizationParentUrl": optimization["parentUrl"] if optimization else "",
                "context": context,
            },
        )
        return {"saved": True}

    def execution_context(self, project, context):
        """生成时更新自动统计的字段，手动输入的数量沿用保存值。"""
        execution = context.get("execution") or {}
        if fields := execution.get("caseFields"):
            counts = case_counts(project_casebook(self.store, project)) or {}
            return {**context, "execution": {**execution, **{key: counts.get(key) for key in fields}}}
        batch = execution.get("batch")
        if not batch:
            return context
        if self.read_case_results is None:
            raise WorkspaceError("当前工作台无法读取批次用例结果", 409)
        data = self.read_case_results(project, batch)
        counts = data["counts"]
        return {
            **context,
            "execution": {
                "batch": batch,
                "passed": counts["PASS"],
                "failed": counts["FAIL"],
                "blocked": counts["BLOCKED"],
                "incomplete": counts["INCOMPLETE"],
                "notTested": counts["NOT_TESTED"],
                "source": "执行批次 · " + data["title"],
            },
        }

    @staticmethod
    def preview_items(data):
        """只向确认窗返回缺陷编号、标题和当前状态。"""
        return sorted(
            (
                {"id": item["ident"], "title": item["title"], "state": item["issue_state"]["title"]}
                for item in render_report.validate_source(data)
            ),
            key=lambda item: item["id"],
        )

    @staticmethod
    def preview_digest(items):
        """确认时检查列表有没有变动，避免替换用户刚核对的缺陷。"""
        return documents.digest(json.dumps(items, ensure_ascii=False, sort_keys=True))

    def preview(self, project):
        """按当前来源刷新缺陷列表，确认前不下载远端图片。"""
        config = self.config(project)
        item = documents.current(self.store, project, "reports")
        old = saved_report(item)
        settings = self.settings(project, config)
        try:
            if config["parentUrl"]:
                client = self.remote.client_factory(config)
                with TemporaryDirectory(prefix="runner-report-preview-") as folder:
                    data = collect(client, config, Path(folder), None, image_filter=lambda _: False)
            else:
                data = self.local_bugs(project)
            items = self.preview_items(data)
        except WorkspaceError:
            raise
        except (ValueError, KeyError, TypeError, AttributeError, OSError) as error:
            raise WorkspaceError("读取缺陷列表失败，请检查项目绑定及 Gitee 权限", 502) from error
        return {
            "items": items,
            "source": "gitee" if config["parentUrl"] else "workbench",
            "preview": self.preview_digest(items),
            "revision": item["revision"],
            "selected": old.get("bugStatuses"),
            "configured": bool(settings or old.get("testContext")),
        }

    def generate(self, project, payload):
        """生成或更新报告，旧内容保留到完整读取、渲染和并发检查通过。"""
        with self.lock:
            if project in self.running:
                raise WorkspaceError("该项目正在生成报告，请等本次完成", 409)
            self.running.add(project)
        try:
            return self._generate(project, payload)
        finally:
            with self.lock:
                self.running.remove(project)

    def _generate(self, project, payload):
        item = documents.current(self.store, project, "reports")
        old = saved_report(item)
        config = self.config(project)
        mode = payload.get("mode")
        if mode == "configured":
            settings = self.settings(project, config)
            if settings:
                settings = {
                    **settings,
                    "context": self.execution_context(project, settings["context"]),
                }
            if settings and (
                not old
                or settings["context"] != old.get("testContext")
                or settings.get("optimizationParentUrl", "")
                != (old.get("optimizationSourceUrl") or "")
            ):
                payload = {**payload, **settings}
                mode = "new"
            elif old.get("testContext"):
                mode = "refresh"
            else:
                raise WorkspaceError("请先在报告配置中保存测试信息", 409)
            if not isinstance(payload.get("preview"), str) or not isinstance(
                payload.get("states"), list
            ):
                raise WorkspaceError("请先核对缺陷列表并选择状态")
        if mode not in ("new", "refresh"):
            raise WorkspaceError("请选择生成新报告或更新已有报告")
        if payload.get("base") != item["revision"]:
            raise WorkspaceError("当前报告已有更新，请重新读取后再生成", 409)
        statuses = payload.get("states")
        if statuses is not None and not (
            isinstance(statuses, list)
            and len(statuses) <= 100
            and all(isinstance(s, str) and 0 < len(s) <= 100 and s != "已取消" for s in statuses)
        ):
            raise WorkspaceError("缺陷状态选择无效")
        selected = set(statuses) if statuses is not None else None
        url = (
            old.get("optimizationSourceUrl")
            if mode == "refresh"
            else payload.get("optimizationParentUrl")
        )
        if mode == "refresh" and not old.get("testContext"):
            raise WorkspaceError("原报告没有已确认的测试信息，请生成新一轮报告")
        optimization = optimization_config(config, url)
        if old.get("sourceUrl") and render_report.parent_identity(config["parentUrl"]) != (
            render_report.parent_identity(old["sourceUrl"])
        ):
            raise WorkspaceError("当前 Bug 父项与已有报告不同，请先核对项目绑定", 409)
        if optimization and old.get("optimizationSourceUrl") and render_report.parent_identity(
            optimization["parentUrl"]
        ) != (render_report.parent_identity(old["optimizationSourceUrl"])):
            raise WorkspaceError("待优化项父链接与已有报告不同，请先核对项目来源", 409)
        context = test_context(payload) if mode == "new" else old["testContext"]
        context = self.execution_context(project, context)
        zone = timezone_name(payload.get("timezone"))
        groups = []
        if mode == "new":
            scoped = [
                row
                for row in case_groups(project_casebook(self.store, project))
                if row["title"] in context["features"]
            ]
            if {row["title"] for row in scoped} == set(context["features"]):
                groups = scoped
        client = self.remote.client_factory(config) if config["parentUrl"] else None
        try:
            with TemporaryDirectory(prefix="runner-report-") as folder:
                root = Path(folder)
                known_images = {}

                def image(url):
                    gitee.public_image_url(url)
                    if url not in known_images:
                        path = root / gitee.sha(url.encode())
                        path.write_bytes(client.image(url))
                        known_images[url] = path
                    return known_images[url].read_bytes()

                def included(row):
                    return selected is None or row["issue_state"]["title"] in selected

                bugs = (
                    collect(client, config, root / "bugs", image, image_filter=included)
                    if client is not None
                    else self.local_bugs(project)
                )
                if payload.get("preview"):
                    items = self.preview_items(bugs)
                    if self.preview_digest(items) != payload["preview"]:
                        raise WorkspaceError("缺陷列表有变化，请重新读取后确认", 409)
                    if selected is not None and not selected <= {item["state"] for item in items}:
                        raise WorkspaceError("请选择当前列表中的缺陷状态")
                data = self._input(root, "bugs", bugs)
                optimization_data = None
                images = bugs["imageMap"]
                if optimization:
                    optimizations = collect(
                        client, optimization, root / "optimizations", image, check_program=False
                    )
                    optimization_data = self._input(root, "optimizations", optimizations)
                    images = {**images, **optimizations["imageMap"]}
                image_map = self._input(root, "images", images)
                context_path = self._input(root, "context", context)
                baseline = root / "baseline.html" if item["content"] else None
                if baseline:
                    baseline.write_text(item["content"], encoding="utf-8")
                output = root / "report.html"
                # 能明确匹配的品牌可使用既有 Skill 素材。项目自身不依赖品牌注册。
                try:
                    brand = render_report.select_logo(
                        bugs["parent"]["title"], baseline=item["content"] or ""
                    )
                except ValueError:
                    brand = None
                logo = brand["projectId"] if brand else None
                result = render_report.render(
                    SimpleNamespace(
                        data=str(data),
                        optimization_data=str(optimization_data) if optimization_data else None,
                        image_map=str(image_map),
                        test_context=str(context_path),
                        baseline=str(baseline) if baseline else None,
                        output=str(output),
                        logo=logo,
                        no_logo=logo is None,
                        timezone=zone,
                        allow_image_download=False,
                        replace=False,
                        new_round=mode == "new",
                        case_groups=groups,
                        bug_statuses=selected,
                    )
                )
                if self.config(project) != config:
                    raise WorkspaceError("读取期间项目绑定已变化，请重新生成", 409)
                saved = documents.publish(
                    self.store,
                    project,
                    "reports",
                    output.read_text(encoding="utf-8"),
                    item["revision"],
                )
        except WorkspaceError:
            raise
        except (ValueError, KeyError, TypeError, AttributeError, OSError) as error:
            raise WorkspaceError(
                "报告读取或校验失败。请核对缺陷来源、正文和图片，平台保留原报告", 502
            ) from error
        return {
            **saved,
            "bugCount": result["bugs"],
            "optimizationCount": result["optimizations"],
            "context": context,
        }

    @staticmethod
    def _input(root, name, data):
        path = root / (name + ".json")
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path
