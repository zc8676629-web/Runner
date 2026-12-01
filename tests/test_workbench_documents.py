"""核验工作台项目文档的发布、编辑及项目隔离。"""

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from workbench import case_results, casebooks, documents  # noqa: E402
from workbench.server import create_app  # noqa: E402
from workbench.store import Store, WorkspaceError  # noqa: E402


@pytest.fixture
def platform(tmp_path):
    store = Store(tmp_path / "workbench")
    primary = store.create_project("测试环境", "fixture")["id"]
    secondary = store.create_project("另一个环境", "fixture")["id"]
    with TestClient(create_app(store, tmp_path, roots=[]), base_url="http://127.0.0.1") as client:
        yield store, primary, secondary, client


def script(key, body):
    return f'<script id="{key}">{body}</script>'


def case_document():
    data = {
        "schemaVersion": 1,
        "id": "old-suite",
        "revision": 2,
        "groups": [],
        "cases": [{"id": "case-1", "result": "pass", "note": "原备注"}],
    }
    app = "async function saveFile() {\n      await saveTargetReady;\n}"
    parts = [
        script("workbench-model", "{}"),
        script("workbench-app", app),
        script("workbench-data", json.dumps(data)),
    ]
    return "<html><head></head><body>" + "".join(parts) + "</body></html>"


def test_publish_legacy_casebook_and_save_editor_data(platform, tmp_path):
    store, project, other, client = platform
    old = tmp_path / "legacy.html"
    html = case_document()
    old.write_text(html)
    casebooks.bind(store, project, old)
    item = documents.current(store, project, "cases")
    before = item["revision"]
    assert not item["managed"] and item["content"] == html
    url = f"/api/projects/{project}/casebook"
    view = client.get(url)
    assert view.status_code == 200 and "runner-casebook-revision" in view.text
    assert "connect-src 'self'" in view.headers["Content-Security-Policy"]
    data = json.loads(casebooks.inline_scripts(html)["workbench-data"])
    data["revision"] += 1
    data["cases"][0]["note"] = "平台备注"
    payload = {"data": data, "base": before}
    origin = {"Origin": "http://127.0.0.1"}
    saved = client.put(url, json=payload, headers=origin)
    assert saved.status_code == 200
    assert saved.json()["managed"] and saved.json()["view"].endswith("&tab=cases")
    assert client.put(url, json=payload, headers=origin).status_code == 409
    assert client.get(f"/api/projects/{other}/casebook").status_code == 404
    assert old.read_text() == html
    stored = documents.current(store, project, "cases")
    assert json.loads(casebooks.inline_scripts(stored["content"])["workbench-data"]) == data
    with pytest.raises(WorkspaceError, match="归属其他项目"):
        documents.publish(store, other, "cases", html, "new")


def test_report_is_project_scoped_and_rejects_stale_updates(platform):
    store, project, other, client = platform
    html = "".join(
        script(key, "{}") for key in ("report-data", "gitee-source", "optimization-source")
    )
    html += script("report-app", "console.log('fixture');")
    html = "<html><head></head><body>" + html + "</body></html>"
    result = documents.publish(store, project, "reports", html, "new")
    assert result["view"].endswith("&tab=reports")
    assert client.get(f"/api/projects/{project}").json()["report"] == result["revision"]
    view = client.get(f"/api/projects/{project}/report")
    assert view.status_code == 200 and 'data-runtime="runner-theme"' in view.text
    assert "runner-doc-card" in view.text
    assert casebooks.inline_scripts(view.text) == casebooks.inline_scripts(html)
    assert documents.current(store, project, "reports")["content"] == html
    policy = view.headers["Content-Security-Policy"]
    assert "sandbox allow-scripts" in policy and "allow-same-origin" not in policy
    assert client.get(f"/api/projects/{other}/report").status_code == 404
    with pytest.raises(WorkspaceError, match="项目文档已更新"):
        documents.publish(store, project, "reports", html, "new")


def test_batch_case_results_require_matching_expectations_and_keep_saved_notes(platform, tmp_path):
    import hashlib
    import os

    store, project, other, client = platform
    data = {
        "id": "old-suite",
        "schemaVersion": 1,
        "revision": 1,
        "groups": [],
        "cases": [
            {
                "id": "case-1",
                "code": "A-01",
                "title": "提交",
                "expected": ["提交成功"],
                "note": "保留",
            },
            {
                "id": "case-2",
                "code": "A-02",
                "title": "校验",
                "expected": ["显示提示"],
                "result": "pass",
            },
            {"id": "case-3", "code": "A-03", "title": "更新", "expected": ["新版结果"]},
            {"id": "case-4", "code": "A-04", "title": "登录", "expected": ["登录成功"]},
        ],
    }
    original = case_document()
    old_data = casebooks.inline_scripts(original)["workbench-data"]
    documents.publish(store, project, "cases", original.replace(old_data, json.dumps(data)), "new")
    queue = tmp_path / "batch"
    run = queue / "runs" / "check"
    run.mkdir(parents=True)
    (queue / "queue.json").write_text(
        json.dumps(
            {
                "project_id": "fixture",
                "tasks": {"check": {"status": "blocked"}},
            }
        )
    )
    requirements = [
        {
            "case_id": case["code"],
            "title": case["title"],
            "expectations": [
                {
                    "id": case["id"],
                    "original": "旧版结果" if case["id"] == "case-3" else case["expected"][0],
                }
            ],
        }
        for case in data["cases"]
    ]
    (run / "plan.json").write_text(
        json.dumps(
            {
                "project_id": "fixture",
                "case_requirements": requirements,
            }
        )
    )
    report = {
        "project_id": "fixture",
        "cases": [
            {
                "case_id": case["case_id"],
                "result": status,
                "coverage_complete": status != "BLOCKED",
                "inventory_bound": True,
                "expectations": [{**case["expectations"][0], "result": status}],
            }
            for case, status in zip(requirements, ("PASS", "FAIL", "PASS", "BLOCKED"), strict=True)
        ],
    }
    (run / "expectation-results.json").write_text(json.dumps(report))
    header = {"Origin": "http://127.0.0.1"}
    response = client.post(
        f"/api/projects/{project}/queues",
        json={"path": str(queue)},
        headers=header,
    )
    assert response.status_code == 200
    batch = hashlib.sha256(os.fsencode(queue.resolve())).hexdigest()[:24]
    route = f"/api/projects/{project}/queues/{batch}/case-results"
    preview = client.get(route).json()
    assert preview["counts"] == {
        "PASS": 1,
        "FAIL": 1,
        "BLOCKED": 1,
        "INCOMPLETE": 0,
        "NOT_TESTED": 1,
    }
    assert preview["excluded"] == 1
    assert client.get(route.replace(project, other)).status_code == 404
    assert (
        client.post(
            route, json={"snapshot": preview["snapshot"], "cases": ["case-4"]}, headers=header
        ).status_code
        == 409
    )
    saved = client.post(
        route, json={"snapshot": preview["snapshot"], "cases": ["case-1"]}, headers=header
    )
    assert saved.status_code == 200 and saved.json()["updated"] == 1
    assert (
        client.post(
            route, json={"snapshot": preview["snapshot"], "cases": ["case-2"]}, headers=header
        ).status_code
        == 409
    )
    content = documents.current(store, project, "cases")["content"]
    after = json.loads(casebooks.inline_scripts(content)["workbench-data"])
    assert after["revision"] == 2
    assert after["cases"] == [{**data["cases"][0], "result": "pass"}, *data["cases"][1:]]


def test_test_set_route_links_require_current_expectations(platform, tmp_path):
    store, project, other, _ = platform
    original = case_document()
    snapshot = casebooks.inline_scripts(original)["workbench-data"]
    book = json.loads(snapshot)
    book["cases"][0].update(code="A-01", title="提交", expected=["显示成功", "状态更新"])
    documents.publish(store, project, "cases", original.replace(snapshot, json.dumps(book)), "new")
    prepared = {"design": {"expected": [
        "A-01｜只检查提交提示。用例原预期：显示成功；状态更新",
        "A-01｜旧版。用例原预期：关闭窗口",
    ]}}
    with store.connection(write=True) as db:
        db.execute(
            "INSERT INTO test_set(id,project,title,prepared,batch,queued) VALUES(?,?,?,?,?,1)",
            ("set-fixture", project, "提交路线", json.dumps(prepared), str(tmp_path)),
        )
    store = Store(store.directory)
    reviewed = {
        **prepared,
        "case_reviews": {"case-1": {
            "expected": "显示成功；状态更新", "result": "PASS",
            "evidence": ["proof.jpg"], "note": "核对提示与状态",
        }},
    }
    with store.connection(write=True) as db:
        db.execute(
            "INSERT INTO test_set_runs(task_id,test_id,batch,prepared,state) VALUES(?,?,?,?,'queued')",
            ("set-run-fixture", "set-fixture", str(tmp_path / "repeat"), json.dumps(reviewed)),
        )
    links = case_results.test_set_links(Store(store.directory), project)
    [linked] = links[(str(tmp_path), "set-fixture")]
    assert linked["case_link"] == "case-1"
    assert linked["coverage"] == "只检查提交提示"
    assert linked["result"] == "INCOMPLETE"
    assert links[(str(tmp_path / "repeat"), "set-run-fixture")] == [
        {**linked, "result": "PASS", "review_note": "核对提示与状态"}
    ]
    assert case_results.test_set_links(store, other) == {}
