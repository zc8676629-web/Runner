"""工作台项目内的测试用例和报告，复用生成器产物及用例编辑器。"""

import hashlib
import json
import re
import sqlite3
from pathlib import Path
from urllib.parse import urlencode

from .casebooks import inline_scripts, inspect_book, read_book, script_policy
from .store import WorkspaceError

TABS = ("cases", "reports")
MAX_BYTES = 100 * 1024 * 1024
SAVE_HOOK = "      await saveTargetReady;"
DATA = re.compile(r'(<script\b[^>]*\bid="workbench-data"[^>]*>).*?(</script\s*>)', re.I | re.S)
PLATFORM_SAVE = """
      const platform = document.querySelector('meta[name="runner-casebook-revision"]');
      if (platform) {
        const response = await fetch(location.pathname, {
          method: 'PUT', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ base: platform.content, data: snapshot })
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || '无法保存到当前项目');
        platform.content = result.revision;
        savedRevision = targetRevision; savedFileState = copy(snapshot); persistDraft();
        return;
      }
"""


def digest(html):
    """使用存储的原始正文作为并发校验基线。"""
    return hashlib.sha256(html.encode()).hexdigest()


def report_scripts(html):
    """校验报告结构，并且只允许渲染器提供的交互脚本。"""
    try:
        scripts = inline_scripts(html)
        data_keys = {"report-data", "gitee-source", "optimization-source"}
        if set(scripts) != data_keys | {"report-app"}:
            raise ValueError
        if not all(isinstance(json.loads(scripts[key]), dict) for key in data_keys):
            raise ValueError
    except ValueError as error:
        raise WorkspaceError("请选择包含概览、缺陷和待优化项的测试报告") from error
    return script_policy(scripts["report-app"])


def current(store, project, kind, db=None):
    """返回后台存储的最新文档，兼容尚未迁移到平台存储的旧用例。"""
    if kind not in TABS:
        raise WorkspaceError("请选择测试用例或测试报告")
    if db is None:
        with store.connection() as connection:
            return current(store, project, kind, connection)
    store.project_row(db, project)
    row = db.execute(
        "SELECT document, revision, content FROM project_documents WHERE project=? AND kind=?",
        (project, kind),
    ).fetchone()
    if row:
        return {**dict(row), "managed": True}
    if kind == "cases":
        legacy = db.execute("SELECT * FROM casebooks WHERE project=?", (project,)).fetchone()
        if legacy:
            html, document, scripts = read_book(Path(legacy["path"]))
            if (document, scripts) != (legacy["document"], legacy["scripts"]):
                raise WorkspaceError("原用例文档或编辑器已更换，请先核对来源", 409)
            return {
                "document": document,
                "revision": digest(html),
                "content": html,
                "managed": False,
            }
    return {"document": None, "revision": "new", "content": None, "managed": False}


def info(item, project, kind):
    """返回项目链接和并发校验版本，正文由专门入口读取。"""
    return {
        "project": project,
        "kind": kind,
        "revision": item["revision"],
        "managed": item["managed"],
        "document": item["document"],
        "view": "/?" + urlencode({"project": project, "tab": kind}),
    }


def publish(store, project, kind, html, base):
    """从工具生成的内存/临时内容发布，旧文档内容有变化时拒绝覆盖。"""
    if len(html.encode()) > MAX_BYTES:
        raise WorkspaceError("项目文档超过 100 MiB", 413)
    if kind == "cases":
        _, document, _ = inspect_book(html)
        scripts = inline_scripts(html)
        if scripts["workbench-app"].count(SAVE_HOOK) != 1:
            raise WorkspaceError("用例编辑器版本不支持平台保存，请使用当前模板或迁移原数据")
    else:
        report_scripts(html)
        document = "report"
    revision = digest(html)
    with store.connection(write=True) as db:
        prior = current(store, project, kind, db)
        if base != prior["revision"]:
            raise WorkspaceError("项目文档已更新，请读取最新内容后重试", 409)
        if kind == "cases":
            if prior["document"] and document != prior["document"]:
                raise WorkspaceError("更新用例时须保留已有文档编号", 409)
            if prior["content"]:
                previous = json.loads(inline_scripts(prior["content"])["workbench-data"])
                updated = json.loads(scripts["workbench-data"])
                if updated != previous and (
                    type(updated.get("revision")) is not int
                    or updated["revision"] <= previous.get("revision", 0)
                ):
                    raise WorkspaceError("更新用例内容时须递增用例数据版本", 409)
            used = db.execute(
                "SELECT 1 FROM project_documents WHERE kind='cases' AND document=? AND project<>? "
                "UNION ALL SELECT 1 FROM casebooks WHERE document=? AND project<>?",
                (document, project, document, project),
            ).fetchone()
            if used:
                raise WorkspaceError("该用例文档编号已归属其他项目", 409)
        if revision != base or not prior["managed"]:
            try:
                db.execute(
                    "INSERT INTO project_documents VALUES(?,?,?,?,?) "
                    "ON CONFLICT(project,kind) DO UPDATE SET document=excluded.document,"
                    "revision=excluded.revision, content=excluded.content",
                    (project, kind, document, revision, html),
                )
            except sqlite3.IntegrityError as error:
                raise WorkspaceError("项目文档保存冲突", 409) from error
    return info({"revision": revision, "document": document, "managed": True}, project, kind)


def edit_cases(store, project, base, data):
    """保存到当前项目，首次保存可接管原先关联的用例文档。"""
    item = current(store, project, "cases")
    if item["content"] is None or item["revision"] != base:
        raise WorkspaceError("项目用例已更新，请核对最新版本后再保存", 409)
    if not isinstance(data, dict) or data.get("id") != item["document"]:
        raise WorkspaceError("用例快照与当前项目不一致", 409)
    body = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    updated, count = DATA.subn(lambda match: match[1] + body + match[2], item["content"])
    if count != 1:
        raise WorkspaceError("当前用例数据无法保存")
    return publish(store, project, "cases", updated, base)


def supports_platform_save(html):
    """识别可以从平台提交数据的用例模板。"""
    return bool(html and inline_scripts(html)["workbench-app"].count(SAVE_HOOK) == 1)


def render_platform_book(item):
    """仅在平台视图加入保存桥，原版模板及导出能力保留。"""
    from .casebooks import workspace_theme

    html = item["content"].replace(SAVE_HOOK, PLATFORM_SAVE + SAVE_HOOK, 1)
    html = html.replace("'已保存到文件'", "'已保存到项目'", 1)
    html = html.replace(
        "当前修改已在原文件中，无需重复保存", "当前项目没有待保存的用例修改", 1
    )
    html = html.replace(
        "const targetHint = fileHandle ?",
        """const targetHint = document.querySelector('meta[name="runner-casebook-revision"]')
      ? '点击保存将更新当前项目的用例' : fileHandle ?""",
        1,
    )
    revision = f'<meta data-runtime="runner-save" name="runner-casebook-revision" content="{item["revision"]}">'
    html = workspace_theme(html.replace("</head>", revision + "</head>", 1))
    _, _, scripts = inspect_book(html)
    policy = (
        f"default-src 'none'; script-src {scripts}; style-src 'unsafe-inline'; connect-src 'self'; "
        "img-src data: blob:; frame-ancestors 'self'; base-uri 'none'; form-action 'none'"
    )
    return html, policy
