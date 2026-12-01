"""按项目读取本机已关联的单文件用例工作台，保留原页面的编辑和保存逻辑。"""

import base64
import hashlib
import json
import re
import sqlite3
from html import escape
from pathlib import Path

from .store import WorkspaceError

SCRIPTS = re.compile(r"<script\b([^>]*)>(.*?)</script\s*>", re.I | re.S)
SCRIPT_ID = re.compile(r"""\bid\s*=\s*["']([^"']+)["']""", re.I)
THEME = Path(__file__).with_name("casebook-theme.css")
FILTER = "function filtered(overrides) { return M.select(state, Object.assign({}, filters, overrides)); }"
COPY_CLEANUP = "    root.querySelectorAll('[data-runtime]').forEach((node) => node.remove());"


def linked_view(html, cases):
    """仅在平台查看时限定为任务关联的实际用例，导出仍使用原模板。"""
    if not cases or html.count(FILTER) != 1:
        return html
    payload = json.dumps(cases, ensure_ascii=False).replace("<", "\\u003c")
    replacement = f"""
  const requestedCases = new Set({payload});
  const linkedCases = new Set(state.cases.filter((item) =>
    requestedCases.has(item.id) || requestedCases.has(item.code)).map((item) => item.id));
  let linkActive = requestedCases.size > 0;
  const clearLinked = document.getElementById('reset-filters');
  if (linkActive && clearLinked) {{
    clearLinked.dataset.runnerOriginalLabel = clearLinked.textContent;
    clearLinked.textContent = '显示全部用例';
    clearLinked.addEventListener('click', () => {{
      linkActive = false;
      clearLinked.textContent = clearLinked.dataset.runnerOriginalLabel;
      delete clearLinked.dataset.runnerOriginalLabel;
    }}, {{ once: true, capture: true }});
  }}
  function filtered(overrides) {{
    const cases = M.select(state, Object.assign({{}}, filters, overrides));
    return linkActive ? cases.filter(item => linkedCases.has(item.id)) : cases;
  }}"""
    return html.replace(FILTER, replacement, 1)


def standalone_copy(embedded, original):
    """保留实时用例数据，但让内置下载恢复独立文件的原编辑器。"""
    current_app = inline_scripts(embedded)["workbench-app"]
    original_app = inline_scripts(original)["workbench-app"]
    if current_app == original_app or current_app.count(COPY_CLEANUP) != 1:
        return embedded
    template = (
        '<template id="runner-casebook-source-app" data-runtime="runner-export">'
        + escape(original_app)
        + "</template>"
    )
    cleanup = """
    root.querySelector('#workbench-app').textContent =
      root.querySelector('#runner-casebook-source-app').content.textContent;
    const reset = root.querySelector('[data-runner-original-label]');
    if (reset) {
      reset.textContent = reset.dataset.runnerOriginalLabel;
      delete reset.dataset.runnerOriginalLabel;
    }
"""
    app = current_app.replace(COPY_CLEANUP, cleanup + COPY_CLEANUP, 1)
    return embedded.replace(current_app, app, 1).replace("</head>", template + "</head>", 1)


def read_book(path):
    """校验单文件工作台，区分可编辑的数据和实际运行的两个脚本。"""
    try:
        html = path.read_text(encoding="utf-8-sig")
    except OSError as error:
        raise WorkspaceError("无法读取关联的用例源文件，请检查文件位置", 404) from error
    except UnicodeError as error:
        raise WorkspaceError("用例源文件不是有效的 UTF-8 文档") from error
    return inspect_book(html)


def inline_scripts(html):
    """读取有唯一 ID 的内嵌脚本，拒绝从网页加载其他脚本。"""
    scripts = {}
    for attrs, body in SCRIPTS.findall(html):
        match = SCRIPT_ID.search(attrs)
        if not match or match[1] in scripts or re.search(r"\bsrc\s*=", attrs, re.I):
            raise ValueError
        scripts[match[1]] = body
    return scripts


def script_policy(*sources):
    """为实际服务的内嵌脚本生成 CSP 哈希。"""
    return " ".join(
        "'sha256-" + base64.b64encode(hashlib.sha256(body.encode()).digest()).decode() + "'"
        for body in sources
    )


def inspect_book(html):
    """验证用例文档，计算应用及模型脚本的签名。"""
    try:
        scripts = inline_scripts(html)
        if set(scripts) != {"workbench-data", "workbench-app", "workbench-model"}:
            raise ValueError
        data = json.loads(scripts.pop("workbench-data"))
        if not (
            isinstance(data, dict)
            and data.get("schemaVersion") == 1
            and isinstance(data.get("id"), str)
            and data["id"]
            and isinstance(data.get("groups"), list)
            and isinstance(data.get("cases"), list)
        ):
            raise ValueError
    except (UnicodeError, ValueError) as error:
        raise WorkspaceError("请选择含用例数据、模型和编辑器的单文件 HTML 工作台") from error
    return html, data["id"], script_policy(*(scripts[key] for key in sorted(scripts)))


def bind(store, project, path):
    """由本机 CLI 关联可信文件；同一文档及其浏览器草稿只归属一个项目。"""
    path = Path(path).expanduser().resolve()
    _, document, scripts = read_book(path)
    try:
        with store.connection(write=True) as db:
            store.project_row(db, project)
            if db.execute(
                "SELECT 1 FROM project_documents WHERE kind='cases' AND project=?", (project,)
            ).fetchone():
                raise WorkspaceError("该项目的用例已由平台保存，请更新项目文档", 409)
            if db.execute(
                "SELECT 1 FROM project_documents WHERE kind='cases' AND document=?", (document,)
            ).fetchone():
                raise WorkspaceError("这个用例文档已归属其他项目", 409)
            db.execute(
                "INSERT INTO casebooks(project,path,document,scripts) VALUES(?,?,?,?) "
                "ON CONFLICT(project) DO UPDATE SET path=excluded.path,document=excluded.document,"
                "scripts=excluded.scripts",
                (project, str(path), document, scripts),
            )
    except sqlite3.IntegrityError as error:
        raise WorkspaceError("这个用例文件或同编号文档已关联其他项目", 409) from error
    return {"linked": True, "file": path.name}


def render_book(store, project):
    """按已登记的项目取文件，限制脚本为关联时的版本；主题只用于嵌入视图。"""
    with store.connection() as db:
        record = db.execute("SELECT * FROM casebooks WHERE project=?", (project,)).fetchone()
    if record is None:
        raise WorkspaceError("当前项目还没有关联测试用例", 404)
    html, document, scripts = read_book(Path(record["path"]))
    if (document, scripts) != (record["document"], record["scripts"]):
        raise WorkspaceError("源文件的文档编号或编辑器已更换，请重新关联此项目", 409)
    html = workspace_theme(html)
    policy = (
        f"default-src 'none'; script-src {scripts}; style-src 'unsafe-inline'; "
        "img-src data: blob:; frame-ancestors 'self'; base-uri 'none'; form-action 'none'"
    )
    return html, policy


def workspace_theme(html):
    """给工作台内嵌用例和报告共用样式，原文档和导出不写入这些样式。"""
    theme = '<style data-runtime="runner-theme">' + THEME.read_text(encoding="utf-8") + "</style>"
    return re.sub(r"</head\s*>", lambda match: theme + match[0], html, count=1, flags=re.I)
