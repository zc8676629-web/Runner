"""核验项目内整套报告生成、只读采集、导出原文及失败后保留原报告。"""

import base64
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from workbench import casebooks, documents  # noqa: E402
from workbench.server import create_app  # noqa: E402
from workbench.store import Store  # noqa: E402

PARENT = "https://e.gitee.com/fixture/issues/table?issue="
IMAGE = "https://foruda.gitee.com/images/report-fixture/test.png"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAYAAABytg0kAAAAFUlEQVR4nGOUDFnxn4GBgYEJRIAwAB"
    "7pAhhiU+ZJAAAAAElFTkSuQmCC"
)


class ReportClient:
    """可控制的官方 API 返回，仅接受 GET。"""

    def __init__(self):
        self.calls = []
        self.bad_page = False
        self.broken_image = False
        self.extra_bug = False

    def api(self, method, path):
        assert method == "GET"
        self.calls.append(path)
        if path.endswith("?qt=ident"):
            defect = "BUGROOT" in path
            return 200, {
                "id": 10 if defect else 20,
                "ident": "BUGROOT" if defect else "OPTROOT",
                "title": "测试项目 V1.0",
                "program_id": 5 if defect else 6,
                "created_at": "2026-01-01T09:00:00+08:00",
            }
        if "/children?" in path:
            ids = [11, 12] if path.startswith("/issues/10") else [21]
            if self.extra_bug and path.startswith("/issues/10"):
                ids.append(13)
            return 200, {
                "total_count": len(ids) + int(self.bad_page),
                "data": [{"id": item} for item in ids],
            }
        issue = int(path.rsplit("/", 1)[-1])
        return 200, {
            "id": issue,
            "parent_id": 10 if issue < 20 else 20,
            "ident": f"ITEM{issue}",
            "title": f"校验条目{issue}",
            "description": f"原正文\n\n![现场]({IMAGE})",
            "description_html": (
                f'<p>第一组</p><p><img src="{IMAGE}" alt="全景"><br>'
                f'<img src="{IMAGE}" alt="局部"></p>\n'
                f'<p>另一处现场</p><p><img src="{IMAGE}" alt="对照"></p>'
                if issue == 21 else None
            ),
            "issue_state": {"title": {12: "已取消", 13: "已验收"}.get(issue, "待处理")},
            "issue_type": {"title": "缺陷" if issue < 20 else "需求池"},
            "priority_human": "主要",
        }

    def image(self, url):
        assert url == IMAGE
        self.calls.append(url)
        return b"failed" if self.broken_image else PNG


def test_generate_scoped_report_refresh_and_export(tmp_path):
    pytest.importorskip("PIL")
    store = Store(tmp_path / "store")
    project = store.create_project("测试项目", "fixture")["id"]
    other = store.create_project("其他项目", "fixture")["id"]
    store.bind_config(
        project,
        {
            "schemaVersion": 1,
            "enterpriseId": 4,
            "programId": 5,
            "issueTypeId": 7,
            "category": "bug",
            "parentUrl": PARENT + "BUGROOT",
            "credential": {"env": "FIXTURE"},
        },
    )
    cases = """<html><head></head><body>
    <script id="workbench-data" type="application/json">{"schemaVersion":1,"id":"tests",
    "revision":1,"groups":[{"id":"one","title":"生成结果"}],"cases":[{"id":"a",
    "groupId":"one","priority":"P1","scope":"smoke"}]}</script>
    <script id="workbench-model">window.model={};</script>
    <script id="workbench-app">async function saveFile() {
      await saveTargetReady;
    }</script></body></html>"""
    documents.publish(store, project, "cases", cases, "new")
    fake = ReportClient()
    origin = {"Origin": "http://127.0.0.1"}
    input_data = {
        "base": "new",
        "mode": "new",
        "optimizationParentUrl": PARENT + "OPTROOT",
        "timezone": "Asia/Shanghai",
        "context": {
            "confirmed": True,
            "features": ["生成结果"],
            "period": {"start": "2026-01-01T09:00:00+08:00", "end": "2026-01-02T18:00:00+08:00"},
            "datePrecision": "day",
            "execution": {"passed": 0, "failed": 1},
        },
    }
    base = f"/api/projects/{project}"
    with TestClient(
        create_app(store, tmp_path, roots=[], client_factory=lambda _: fake),
        base_url="http://127.0.0.1",
    ) as client:
        options = client.get(base + "/report/options?prepare=true").json()
        assert options["suggestedStart"] == input_data["context"]["period"]["start"]
        assert options["featureOptions"] == ["生成结果"]
        assert (
            client.post(
                base + "/report/generate", json={**input_data, "context": None}, headers=origin
            ).status_code
            == 400
        )
        generated = client.post(base + "/report/generate", json=input_data, headers=origin)
        assert generated.status_code == 200, generated.text
        data = generated.json()
        assert data["bugCount"] == 1 and data["optimizationCount"] == 1
        assert fake.calls.count(IMAGE) == 1
        report = client.get(base + "/report").text
        assert "ITEM12" not in report and "ITEM21" in report
        assert "data:image/png;base64" in report
        group = report.split('<div class="evidence-group">', 1)[1].split("</div>", 1)[0]
        assert group.count('class="image-button"') == 2
        assert 'alt="全景"' in group and 'alt="局部"' in group
        assert '<p>另一处现场</p><p><span class="evidence">' in report
        assert "<dt>通过</dt><dd>0 条</dd><dd>0.0%</dd>" in report
        assert "<dt>未通过</dt><dd>1 条</dd><dd>100.0%</dd>" in report
        assert "用例统计依据：当前项目测试用例" in report
        assert client.get(f"/api/projects/{other}/report").status_code == 404

        exported = client.get(base + "/documents/reports/export")
        assert 'data-runtime="runner-theme"' not in exported.text
        assert casebooks.workspace_theme(exported.text) == report
        assert "attachment" in exported.headers["Content-Disposition"]
        exported_cases = client.get(base + "/documents/cases/export")
        assert (
            exported_cases.text == cases and "runner-casebook-revision" not in exported_cases.text
        )

        refresh = {"base": data["revision"], "mode": "refresh", "timezone": "Asia/Shanghai"}
        for flag in ("bad_page", "broken_image"):
            setattr(fake, flag, True)
            assert (
                client.post(base + "/report/generate", json=refresh, headers=origin).status_code
                == 502
            )
            assert client.get(base + "/report").text == report
            setattr(fake, flag, False)
        updated = client.post(base + "/report/generate", json=refresh, headers=origin).json()
        assert updated["context"] == data["context"]
        assert updated["revision"]

        fake.extra_bug = True
        fake.calls.clear()
        preview = client.get(base + "/report/preview").json()
        assert preview["configured"]
        assert {row["state"] for row in preview["items"]} == {"待处理", "已验收"}
        assert IMAGE not in fake.calls
        filtered = client.post(
            base + "/report/generate",
            headers=origin,
            json={
                "mode": "configured",
                "base": preview["revision"],
                "timezone": "Asia/Shanghai",
                "preview": preview["preview"],
                "states": ["已验收"],
            },
        )
        assert filtered.status_code == 200, filtered.text
        filtered_html = client.get(base + "/report").text
        assert "ITEM13" in filtered_html and "ITEM11" not in filtered_html
        assert "ITEM21" in filtered_html
        assert client.get(base + "/report/preview").json()["selected"] == ["已验收"]

        # 通过数手动改成 0，未通过数跟随用例页后续保存的结果。
        context = {**input_data["context"], "execution": {
            "passed": 0, "failed": 99, "caseFields": ["failed"],
        }}
        settings = client.put(base + "/report/settings", headers=origin, json={
            "context": context, "optimizationParentUrl": PARENT + "OPTROOT",
        })
        assert settings.status_code == 200
        revision = documents.current(store, project, "cases")["revision"]
        changed = cases.replace('"revision":1', '"revision":2').replace(
            '"scope":"smoke"', '"scope":"smoke","result":"fail"'
        )
        documents.publish(store, project, "cases", changed, revision)
        options = client.get(base + "/report/options").json()
        assert options["caseCounts"] == {"passed": 0, "failed": 1}
        preview = client.get(base + "/report/preview").json()
        updated = client.post(base + "/report/generate", headers=origin, json={
            "mode": "configured", "base": preview["revision"], "timezone": "Asia/Shanghai",
            "preview": preview["preview"], "states": ["已验收"],
        })
        assert updated.status_code == 200, updated.text
        counts = updated.json()["context"]["execution"]
        assert counts["passed"] == 0 and counts["failed"] == 1


def test_report_can_generate_and_refresh_without_optimization_parent(tmp_path):
    """留空、后补和清除待优化项来源都能生成，清除后不会回读旧父项。"""
    store = Store(tmp_path / "store")
    project = store.create_project("测试项目", "fixture")["id"]
    store.bind_config(project, {
        "schemaVersion": 1,
        "enterpriseId": 4,
        "programId": 5,
        "issueTypeId": 7,
        "category": "bug",
        "parentUrl": PARENT + "BUGROOT",
        "credential": {"env": "FIXTURE"},
    })
    base = f"/api/projects/{project}/report"
    origin = {"Origin": "http://127.0.0.1"}
    context = {
        "confirmed": True,
        "features": ["生成结果"],
        "period": {"start": "2026-01-01T09:00:00+08:00", "end": "2026-01-02T18:00:00+08:00"},
        "execution": {"passed": 1, "failed": 0},
    }
    fake = ReportClient()
    with TestClient(
        create_app(store, tmp_path, roots=[], client_factory=lambda _: fake),
        base_url="http://127.0.0.1",
    ) as client:
        def generate(states):
            preview = client.get(base + "/preview").json()
            assert preview["configured"]
            response = client.post(base + "/generate", headers=origin, json={
                "mode": "configured", "base": preview["revision"],
                "preview": preview["preview"], "states": states, "timezone": "Asia/Shanghai",
            })
            assert response.status_code == 200, response.text
            return response.json()

        saved = client.put(base + "/settings", json={"context": context}, headers=origin)
        assert saved.status_code == 200, saved.text
        assert client.get(base + "/options").json()["optimizationParentUrl"] == ""
        fake.calls.clear()
        for _ in range(2):
            data = generate([])
            assert data["bugCount"] == 0 and data["optimizationCount"] == 0
        assert "/issues/OPTROOT?qt=ident" not in fake.calls
        assert "未配置待优化项来源" in client.get(base).text

        saved = client.put(base + "/settings", headers=origin, json={
            "context": context, "optimizationParentUrl": PARENT + "OPTROOT",
        })
        assert saved.status_code == 200, saved.text
        assert generate([])["optimizationCount"] == 1
        assert "ITEM21" in client.get(base).text

        saved = client.put(base + "/settings", headers=origin, json={
            "context": context, "optimizationParentUrl": "",
        })
        assert saved.status_code == 200, saved.text
        assert client.get(base + "/options").json()["optimizationParentUrl"] == ""
        fake.calls.clear()
        assert generate(["待处理"])["optimizationCount"] == 0
        assert "/issues/OPTROOT?qt=ident" not in fake.calls
        report = client.get(base).text
        assert "ITEM11" in report and "ITEM21" not in report
        assert "未配置待优化项来源" in report


def test_unbound_project_generates_local_report_with_saved_bug_and_image(tmp_path):
    store = Store(tmp_path / "store")
    project = store.create_project("本地测试项目", "manual")["id"]
    other = store.create_project("其他项目", "manual")["id"]
    for key, title in ((project, "本地已保存定位"), (other, "其他项目的缺陷")):
        asset = store.save_asset(key, PNG)
        bug = store.new_bug(key)
        store.save_bug(key, bug["id"], 0, {
            "title": title, "body": f"复现正文\n\n![现场](runner-asset:{asset})",
            "assignee": "", "priority": 2,
        })
    store.new_bug(project, title="尚未保存的草稿")
    app = create_app(
        store, tmp_path, roots=[],
        client_factory=lambda _: pytest.fail("Local reports must not call Gitee"),
    )
    location = f"/api/projects/{project}"
    origin = {"Origin": "http://127.0.0.1"}
    with TestClient(app, base_url=origin["Origin"]) as client:
        options = client.get(location + "/report/options?prepare=true")
        assert options.status_code == 200 and options.json()["bugParentUrl"] == ""
        settings = client.put(location + "/report/settings", headers=origin, json={
            "context": {
                "confirmed": True,
                "features": ["示例表单"],
                "period": {
                    "start": "2000-01-01T09:00:00Z",
                    "end": "2000-01-01T10:00:00Z",
                },
                "execution": {"passed": 1, "failed": 0},
            },
        })
        assert settings.status_code == 200, settings.text
        preview = client.get(location + "/report/preview").json()
        assert preview["source"] == "workbench"
        assert preview["configured"] and preview["items"] == [
            {"id": "BUG1", "title": "本地已保存定位", "state": "草稿"}
        ]
        generation = {
            "mode": "configured", "base": preview["revision"], "timezone": "UTC",
            "preview": preview["preview"], "states": ["草稿"],
        }
        generated = client.post(location + "/report/generate", headers=origin, json=generation)
        assert generated.status_code == 200, generated.text
        assert generated.json()["bugCount"] == 1
        report = client.get(location + "/documents/reports/export").text
        assert "来源：本地工作台" in report and "本地已保存定位" in report
        assert 'src="data:image/png;base64,' in report
        assert "其他项目的缺陷" not in report and "尚未保存的草稿" not in report
        assert "https://e.gitee.com" not in report
        generation["base"] = generated.json()["revision"]
        updated = client.post(location + "/report/generate", headers=origin, json=generation)
        assert updated.status_code == 200, updated.text
