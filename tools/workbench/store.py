"""保存项目、Bug 草稿版本和提交记录。Runner 执行状态仍由原队列维护。"""

import json
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .gitee_bug import image_spans, sha, validate_image, validate_parent_url

TEMPLATE = Path(__file__).with_name("default-bug.md")
ID = re.compile(r"[a-z][a-z0-9_-]{0,63}")
SHA = re.compile(r"[a-f0-9]{64}")
SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, product TEXT NOT NULL,
    environment TEXT NOT NULL, config TEXT NOT NULL DEFAULT '{}',
    template TEXT NOT NULL, template_version INTEGER NOT NULL DEFAULT 1,
    synced_at TEXT
);
CREATE TABLE IF NOT EXISTS casebooks (
    project TEXT PRIMARY KEY REFERENCES projects(id), path TEXT UNIQUE NOT NULL,
    document TEXT UNIQUE NOT NULL, scripts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project_documents (
    project TEXT NOT NULL REFERENCES projects(id), kind TEXT NOT NULL,
    document TEXT NOT NULL, revision TEXT NOT NULL, content TEXT NOT NULL,
    PRIMARY KEY(project, kind)
);
CREATE TABLE IF NOT EXISTS project_report_settings (
    project TEXT PRIMARY KEY REFERENCES projects(id), settings TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS batches (
    path TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id), source TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS project_sources (
    path TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id)
);
CREATE TABLE IF NOT EXISTS project_browser_tabs (
    project TEXT PRIMARY KEY REFERENCES projects(id), environment TEXT NOT NULL, targets TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project_browser_environment_tabs (
    project TEXT NOT NULL REFERENCES projects(id), environment TEXT NOT NULL, targets TEXT NOT NULL,
    PRIMARY KEY(project, environment)
);
CREATE TABLE IF NOT EXISTS test_set (
    id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id),
    title TEXT NOT NULL, prepared TEXT NOT NULL, batch TEXT,
    queued INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS test_set_runs (
    task_id TEXT PRIMARY KEY, test_id TEXT NOT NULL REFERENCES test_set(id),
    batch TEXT NOT NULL, prepared TEXT NOT NULL, state TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS test_set_run_route ON test_set_runs(test_id);
CREATE TABLE IF NOT EXISTS bugs (
    id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id),
    source TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0, updated TEXT NOT NULL,
    number INTEGER, diagnostics TEXT NOT NULL DEFAULT '{}', declined INTEGER NOT NULL DEFAULT 0,
    needs_review INTEGER NOT NULL DEFAULT 0,
    UNIQUE(project, source)
);
CREATE TABLE IF NOT EXISTS revisions (
    bug TEXT NOT NULL REFERENCES bugs(id), revision INTEGER NOT NULL,
    draft TEXT NOT NULL, saved_at TEXT NOT NULL, PRIMARY KEY(bug, revision)
);
CREATE TABLE IF NOT EXISTS assets (
    project TEXT NOT NULL REFERENCES projects(id), sha TEXT NOT NULL, mime TEXT NOT NULL,
    PRIMARY KEY(project, sha)
);
CREATE TABLE IF NOT EXISTS submissions (
    bug TEXT PRIMARY KEY REFERENCES bugs(id), revision INTEGER NOT NULL,
    phase TEXT NOT NULL, folder TEXT NOT NULL, issue_id INTEGER, error TEXT, updated TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS issues (
    project TEXT NOT NULL REFERENCES projects(id), id INTEGER NOT NULL,
    record TEXT NOT NULL, tracking TEXT NOT NULL DEFAULT '{}', number INTEGER,
    description_draft TEXT, state_draft TEXT, comments TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY(project, id)
);
CREATE TABLE IF NOT EXISTS bug_notes (
    project TEXT NOT NULL REFERENCES projects(id), number INTEGER NOT NULL, body TEXT NOT NULL,
    PRIMARY KEY(project, number)
);
CREATE TABLE IF NOT EXISTS bug_recycle (
    project TEXT NOT NULL REFERENCES projects(id), number INTEGER NOT NULL, moved_at TEXT NOT NULL,
    PRIMARY KEY(project, number)
);
CREATE TABLE IF NOT EXISTS project_updates (
    project TEXT PRIMARY KEY REFERENCES projects(id), revision INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS bugs_project_updated ON bugs(project, updated DESC);
CREATE INDEX IF NOT EXISTS batches_project ON batches(project);
"""

BUG_ROWS = (
    "SELECT bugs.*,revisions.draft,submissions.phase,submissions.issue_id,submissions.error "
    "FROM bugs JOIN revisions ON revisions.bug=bugs.id AND revisions.revision=bugs.revision "
    "LEFT JOIN submissions ON submissions.bug=bugs.id WHERE bugs.project=?"
)


def project_update_triggers():
    """记录跨进程提交的项目变化，页面无需定时读所有正文。"""
    for table, key, operations in (
        ("projects", "{row}.id", ("INSERT", "UPDATE")),
        ("casebooks", "{row}.project", ("INSERT", "UPDATE", "DELETE")),
        ("project_documents", "{row}.project", ("INSERT", "UPDATE")),
        ("bugs", "{row}.project", ("INSERT", "UPDATE")),
        ("issues", "{row}.project", ("INSERT", "UPDATE", "DELETE")),
        ("bug_notes", "{row}.project", ("INSERT", "UPDATE", "DELETE")),
        ("bug_recycle", "{row}.project", ("INSERT", "DELETE")),
        ("test_set", "{row}.project", ("INSERT", "UPDATE", "DELETE")),
        (
            "test_set_runs",
            "(SELECT project FROM test_set WHERE id={row}.test_id)",
            ("INSERT", "UPDATE", "DELETE"),
        ),
        (
            "submissions",
            "(SELECT project FROM bugs WHERE id={row}.bug)",
            ("INSERT", "UPDATE", "DELETE"),
        ),
    ):
        for operation in operations:
            project = key.format(row="OLD" if operation == "DELETE" else "NEW")
            yield f"""CREATE TRIGGER IF NOT EXISTS workbench_{table}_{operation.lower()}
                AFTER {operation} ON {table} BEGIN
                INSERT INTO project_updates(project,revision) VALUES({project},1)
                ON CONFLICT(project) DO UPDATE SET revision=revision+1;
            END;"""


class WorkspaceError(ValueError):
    """带可展示提示的工作台错误。"""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def current_time():
    """生成用于页面同步和版本记录的 UTC 时间。"""
    return datetime.now(timezone.utc).isoformat()


def required_text(item, label, limit=200):
    """验证表单字符串长度，保留正文内部格式。"""
    if not isinstance(item, str) or not item.strip() or len(item) > limit:
        raise WorkspaceError(f"{label}不能为空，最多 {limit} 字")
    return item


def dump(value):
    """保存可读的 UTF-8 JSON。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def same_issue_body(left, right):
    """忽略换行编码和正文末尾的空行，保留 Markdown 内部格式。"""
    return left.replace("\r\n", "\n").rstrip("\n") == right.replace("\r\n", "\n").rstrip("\n")


def bug_assignment(fields, *, required=False):
    """校验草稿保留的旧选项或本次提交所选的负责人和优先级。"""
    if not isinstance(fields, dict):
        raise WorkspaceError("请选择负责人和优先级")
    assignee = fields.get("assignee", "")
    priority = fields.get("priority")
    if required and (not assignee or priority is None):
        raise WorkspaceError("请选择负责人和优先级")
    if assignee not in ("", "none") and (
        not isinstance(assignee, str) or not re.fullmatch(r"[1-9][0-9]*", assignee)
    ):
        raise WorkspaceError("负责人请选择项目成员或无负责人")
    if priority is not None and (type(priority) is not int or priority not in range(5)):
        raise WorkspaceError("优先级无效")
    return {"assignee": assignee, "priority": priority}


def check_reference_version(item, version):
    """网页所见的导入初稿必须与当前参考稿一致。"""
    current = item["diagnostics"].get("reference_version", "")
    if version is not None and item["revision"] == 0 and current != version:
        raise WorkspaceError("参考稿已更新，请核对最新正文后再操作", 409)


class Store:
    """由网页和命令行共用的数据入口。写入使用短事务和保存版本号。"""

    def __init__(self, directory):
        self.directory = Path(directory).expanduser().resolve()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = self.directory / "workbench.sqlite3"
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA + "\n".join(project_update_triggers()))
        with self.connection(write=True) as db:
            if not any(
                column["name"] == "title" for column in db.execute("PRAGMA table_info(batches)")
            ):
                db.execute("ALTER TABLE batches ADD COLUMN title TEXT NOT NULL DEFAULT ''")
            if "pending_parent_url" not in {row["name"] for row in db.execute("PRAGMA table_info(projects)")}:
                db.execute("ALTER TABLE projects ADD COLUMN pending_parent_url TEXT")
            self.migrate_bug_numbers(db)
            db.execute(
                "INSERT OR IGNORE INTO test_set_runs(task_id,test_id,batch,prepared,state) "
                "SELECT id,id,batch,prepared,CASE queued WHEN 1 THEN 'queued' ELSE 'reserved' END "
                "FROM test_set WHERE batch IS NOT NULL"
            )

    @staticmethod
    def migrate_bug_numbers(db):
        """给旧项目一次性补编号，已绑定的 Gitee 项沿用草稿编号。"""
        for table, column, definition in (
            ("bugs", "number", "INTEGER"),
            ("bugs", "diagnostics", "TEXT NOT NULL DEFAULT '{}'"),
            ("bugs", "declined", "INTEGER NOT NULL DEFAULT 0"),
            ("bugs", "needs_review", "INTEGER NOT NULL DEFAULT 0"),
            ("issues", "number", "INTEGER"),
            ("issues", "description_draft", "TEXT"),
            ("issues", "state_draft", "TEXT"),
            ("issues", "comments", "TEXT NOT NULL DEFAULT '[]'"),
        ):
            if not any(row["name"] == column for row in db.execute(f"PRAGMA table_info({table})")):
                db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        for row in db.execute("SELECT id,project FROM bugs WHERE number IS NULL ORDER BY rowid"):
            db.execute(
                "UPDATE bugs SET number=? WHERE id=?",
                (Store.next_bug_number(db, row["project"]), row["id"]),
            )
        for row in db.execute("SELECT id,project FROM issues WHERE number IS NULL ORDER BY id"):
            db.execute(
                "UPDATE issues SET number=? WHERE project=? AND id=?",
                (Store.issue_bug_number(db, row["project"], row["id"]), row["project"], row["id"]),
            )
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS bug_numbers ON bugs(project,number)")
        db.execute("CREATE INDEX IF NOT EXISTS issue_numbers ON issues(project,number)")

    @staticmethod
    def next_bug_number(db, key):
        """在当前写事务内分配项目的下一个清单编号。"""
        return db.execute(
            "SELECT MAX(COALESCE((SELECT MAX(number) FROM bugs WHERE project=?),0),"
            "COALESCE((SELECT MAX(number) FROM issues WHERE project=?),0),"
            "COALESCE((SELECT MAX(number) FROM bug_notes WHERE project=?),0),"
            "COALESCE((SELECT MAX(number) FROM bug_recycle WHERE project=?),0))+1",
            (key, key, key, key),
        ).fetchone()[0]

    @staticmethod
    def issue_bug_number(db, key, issue_id):
        """提交回读与本地草稿共享同一清单编号。"""
        linked = db.execute(
            "SELECT bugs.number FROM bugs JOIN submissions ON submissions.bug=bugs.id "
            "WHERE bugs.project=? AND submissions.issue_id=? ORDER BY bugs.number LIMIT 1",
            (key, issue_id),
        ).fetchone()
        return linked["number"] if linked else Store.next_bug_number(db, key)

    @contextmanager
    def connection(self, *, write=False):
        """每次操作打开独立连接，写操作在事务内检查版本并提交。"""
        db = sqlite3.connect(self.db)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def project_row(db, key):
        row = db.execute("SELECT * FROM projects WHERE id=?", (key,)).fetchone()
        if row is None:
            raise WorkspaceError("找不到该项目", 404)
        return {**dict(row), "config": json.loads(row["config"])}

    def project(self, key):
        """读取一个工作台项目及其当前草稿规范。"""
        with self.connection() as db:
            return self.project_row(db, key)

    def projects(self):
        """返回全部本机项目，用于切换器。"""
        with self.connection() as db:
            keys = db.execute("SELECT id FROM projects ORDER BY name, id").fetchall()
            return [self.project_row(db, item["id"]) for item in keys]

    def project_updates(self):
        """只读项目版本号，旧项目没有版本记录时使用 0。"""
        with self.connection() as db:
            return dict(db.execute("SELECT project,revision FROM project_updates").fetchall())

    def report_settings(self, key):
        """读取该项目独立保存的报告输入。"""
        with self.connection() as db:
            row = db.execute("SELECT settings FROM project_report_settings WHERE project=?", (key,)).fetchone()
            return json.loads(row["settings"]) if row else {}

    def save_report_settings(self, key, settings):
        """保存表单确认的本机配置，报告本身在生成成功后更新。"""
        with self.connection(write=True) as db:
            self.project_row(db, key)
            db.execute(
                "INSERT INTO project_report_settings VALUES(?,?) "
                "ON CONFLICT(project) DO UPDATE SET settings=excluded.settings",
                (key, dump(settings)),
            )

    def workspace(self, key, *, include_bugs=True):
        """以同一个 SQLite 快照返回项目和当前页面需要的内容。"""
        with self.connection() as db:
            db.execute("BEGIN")
            row = self.project_row(db, key)
            version = db.execute(
                "SELECT revision FROM project_updates WHERE project=?", (key,)
            ).fetchone()
            book = db.execute("SELECT document FROM casebooks WHERE project=?", (key,)).fetchone()
            managed = {
                item["kind"]: item
                for item in db.execute(
                    "SELECT kind,document,revision FROM project_documents WHERE project=?", (key,)
                )
            }
            row["casebook"] = managed["cases"]["document"] if "cases" in managed else (
                book["document"] if book else None
            )
            row["report"] = managed["reports"]["revision"] if "reports" in managed else None
            row["event_version"] = version["revision"] if version else 0
            if include_bugs:
                notes = db.execute("SELECT number,body FROM bug_notes WHERE project=?", (key,))
                row.update(
                    bugs=self.bug_list(db, key),
                    issues=self.issue_list(db, key),
                    bug_notes={item["number"]: item["body"] for item in notes},
                    bug_recycle=self.recycled_bugs(db, key),
                )
            return row

    @staticmethod
    def recycled_bugs(db, key):
        """读取项目回收站的清单编号和移入时间。"""
        return dict(db.execute("SELECT number,moved_at FROM bug_recycle WHERE project=?", (key,)))

    def set_bug_recycle(self, key, numbers, recycled):
        """按项目清单编号一起移动或恢复草稿与已同步条目，保留原始数据。"""
        if (
            not isinstance(recycled, bool)
            or not isinstance(numbers, list)
            or not numbers
            or any(type(number) is not int or number < 1 for number in numbers)
        ):
            raise WorkspaceError("请选择有效的 Bug 清单编号")
        numbers = set(numbers)
        with self.connection(write=True) as db:
            self.project_row(db, key)
            existing = {
                row["number"]
                for row in db.execute(
                    "SELECT number FROM bugs WHERE project=? UNION "
                    "SELECT number FROM issues WHERE project=?",
                    (key, key),
                )
            }
            if not numbers <= existing:
                raise WorkspaceError("部分 Bug 已不在当前项目，请刷新清单", 404)
            if recycled:
                moved_at = current_time()
                db.executemany(
                    "INSERT OR IGNORE INTO bug_recycle(project,number,moved_at) VALUES(?,?,?)",
                    ((key, number, moved_at) for number in numbers),
                )
            else:
                db.executemany(
                    "DELETE FROM bug_recycle WHERE project=? AND number=?",
                    ((key, number) for number in numbers),
                )
            return {"bug_recycle": self.recycled_bugs(db, key)}

    @staticmethod
    def read_bug_note(db, key, number):
        """在当前项目内按清单编号读取备注，也允许读取尚无备注的 Bug。"""
        exists = db.execute(
            "SELECT 1 FROM bugs WHERE project=? AND number=? "
            "UNION ALL SELECT 1 FROM issues WHERE project=? AND number=? LIMIT 1",
            (key, number, key, number),
        ).fetchone()
        if not exists:
            raise WorkspaceError("找不到该项目中的 Bug", 404)
        current = db.execute(
            "SELECT body FROM bug_notes WHERE project=? AND number=?", (key, number)
        ).fetchone()
        return current["body"] if current else ""

    def save_bug_note(self, key, number, body, previous):
        """按项目清单编号保存备注，草稿提交后继续使用同一份记录。"""
        if not isinstance(body, str) or len(body) > 4000 or not isinstance(previous, str):
            raise WorkspaceError("备注最多 4000 字")
        body = body.strip()
        with self.connection(write=True) as db:
            saved = self.read_bug_note(db, key, number)
            if body == saved:
                return {"note": saved}
            if previous != saved:
                raise WorkspaceError("备注已在其他页面更新，请核对最新备注后再保存", 409)
            if body:
                db.execute(
                    "INSERT INTO bug_notes(project,number,body) VALUES(?,?,?) "
                    "ON CONFLICT(project,number) DO UPDATE SET body=excluded.body",
                    (key, number, body),
                )
            else:
                db.execute("DELETE FROM bug_notes WHERE project=? AND number=?", (key, number))
        return {"note": body}

    def create_project(self, name, product, environment=""):
        """新建项目，产品标识与 Runner 适配器命名一致。"""
        name = required_text(name, "项目名称", 100).strip()
        if not isinstance(product, str) or not ID.fullmatch(product):
            raise WorkspaceError("请输入 Runner 产品 ID，例如 example")
        if not isinstance(environment, str) or len(environment) > 200:
            raise WorkspaceError("环境说明最多 200 字")
        key = "p-" + uuid.uuid4().hex[:12]
        with self.connection(write=True) as db:
            db.execute(
                "INSERT INTO projects(id,name,product,environment,template) VALUES(?,?,?,?,?)",
                (key, name, product, environment.strip(), TEMPLATE.read_text(encoding="utf-8")),
            )
        return self.project(key)

    def rename_project(self, key, name):
        """更新本机项目显示名，关联记录继续使用原项目 ID。"""
        name = required_text(name, "项目名称", 100).strip()
        with self.connection(write=True) as db:
            self.project_row(db, key)
            db.execute("UPDATE projects SET name=? WHERE id=? AND name<>?", (name, key, name))
            return self.project_row(db, key)

    def save_template(self, key, version, template):
        """保存项目自己的 Bug 草稿规范，拒绝覆盖别处刚保存的版本。"""
        template = required_text(template, "草稿规范", 50000)
        with self.connection(write=True) as db:
            row = self.project_row(db, key)
            if row["template_version"] != version:
                raise WorkspaceError("草稿规范已有更新，请重新读取后再保存", 409)
            db.execute(
                "UPDATE projects SET template=?,template_version=template_version+1 WHERE id=?",
                (template, key),
            )
        return self.project(key)

    def save_parent_link(self, key, url):
        """保存待绑定的父项链接，现有同步与提交仍使用已核对的配置。"""
        url = validate_parent_url(required_text(url, "父项链接", 4096).strip())
        with self.connection(write=True) as db:
            config = self.project_row(db, key)["config"]
            pending = None if url == config.get("parentUrl") else url
            db.execute("UPDATE projects SET pending_parent_url=? WHERE id=?", (pending, key))
        return {"pending_parent_url": pending}

    def bind_config(self, key, config):
        """保存只读核对后的 Gitee 目标与凭据引用，保留已有提交归属。"""
        with self.connection(write=True) as db:
            prior = self.project_row(db, key)["config"]
            target = ("enterpriseId", "programId", "parentUrl", "issueTypeId")
            changed = prior and any(prior.get(field) != config.get(field) for field in target)
            published = db.execute(
                "SELECT 1 FROM submissions JOIN bugs ON submissions.bug=bugs.id "
                "WHERE bugs.project=? LIMIT 1",
                (key,),
            ).fetchone()
            if changed and published:
                raise WorkspaceError("该项目已有提交记录。其他 Gitee 父项请单独建项目", 409)
            if changed:
                db.execute("DELETE FROM issues WHERE project=?", (key,))
                db.execute("UPDATE projects SET synced_at=NULL WHERE id=?", (key,))
            db.execute("UPDATE projects SET config=?, pending_parent_url=NULL WHERE id=?", (dump(config), key))
        return self.project(key)

    def batches(self, key=None):
        """列出已显式归属项目的现有 Runner 队列。"""
        with self.connection() as db:
            query = "SELECT * FROM batches"
            rows = db.execute(query + " WHERE project=?" if key else query, (key,) if key else ())
            return [dict(row) for row in rows]

    def browser_tabs(self, key, environment=None):
        """读取项目设定的默认标签和绑定时的环境。"""
        with self.connection() as db:
            row = db.execute(
                "SELECT environment,targets FROM project_browser_tabs WHERE project=?", (key,)
            ).fetchone()
            if environment and (
                not row or row["environment"].rstrip("/") != environment.rstrip("/")
            ):
                row = db.execute(
                    "SELECT environment,targets FROM project_browser_environment_tabs "
                    "WHERE project=? AND environment=?",
                    (key, environment.rstrip("/")),
                ).fetchone()
        return (
            {"environment": row["environment"], "targets": json.loads(row["targets"])}
            if row
            else {}
        )

    def save_browser_tabs(self, key, environment, targets):
        """保存已通过当前连接校验的项目标签，实际任务租约由 Runner 管理。"""
        with self.connection(write=True) as db:
            self.project_row(db, key)
            db.execute(
                "INSERT OR IGNORE INTO project_browser_environment_tabs "
                "SELECT project,rtrim(environment,'/'),targets FROM project_browser_tabs WHERE project=?",
                (key,),
            )
            db.execute(
                "INSERT INTO project_browser_environment_tabs VALUES(?,?,?) "
                "ON CONFLICT(project,environment) DO UPDATE SET targets=excluded.targets",
                (key, environment.rstrip("/"), dump(targets)),
            )
            db.execute(
                "INSERT INTO project_browser_tabs VALUES(?,?,?) ON CONFLICT(project) DO UPDATE SET "
                "environment=excluded.environment, targets=excluded.targets",
                (key, environment, dump(targets)),
            )

    def sources(self):
        """返回工作台自动发现队列与草稿的产品目录。"""
        with self.connection() as db:
            rows = db.execute(
                "SELECT s.*, p.product FROM project_sources s JOIN projects p ON p.id=s.project"
            )
            return [dict(row) for row in rows]

    def add_source(self, key, path):
        """关联本机目录，禁止多个项目自动接管相同目录。"""
        root = Path(path).expanduser().resolve()
        if not root.is_dir():
            raise WorkspaceError("找不到这个 Runner 结果目录")
        with self.connection(write=True) as db:
            self.project_row(db, key)
            for row in db.execute("SELECT path,project FROM project_sources"):
                other = Path(row["path"])
                if row["project"] != key and (
                    root.is_relative_to(other) or other.is_relative_to(root)
                ):
                    raise WorkspaceError("这个结果目录已被另一个项目使用", 409)
            db.execute("INSERT OR IGNORE INTO project_sources VALUES(?,?)", (str(root), key))

    def has_runner_diagnostics(self, key, source, diagnostics):
        """查找已经导入同一版参考稿的本地发现。"""
        with self.connection() as db:
            return (
                db.execute(
                    "SELECT 1 FROM bugs WHERE project=? AND source=? AND diagnostics=?",
                    (key, dump(source), dump(diagnostics)),
                ).fetchone()
                is not None
            )

    def link_queue(self, key, path, source="", title=None):
        """关联同产品的队列；一条队列只有一个工作台项目。"""
        path = Path(path).expanduser().resolve()
        try:
            queue = json.loads((path / "queue.json").read_text(encoding="utf-8"))
            product = queue.get("project_id", "example")
            if not isinstance(queue.get("tasks"), dict):
                raise ValueError
        except (OSError, ValueError, AttributeError) as error:
            raise WorkspaceError("这个目录未找到有效 Runner 队列") from error
        if not isinstance(source, str) or len(source) > 200:
            raise WorkspaceError("任务来源最多 200 字")
        if title is not None:
            title = required_text(title, "批次名称", 150).strip()
        with self.connection(write=True) as db:
            project = self.project_row(db, key)
            if product != project["product"]:
                raise WorkspaceError("队列的产品 ID 与当前项目不一致")
            previous = db.execute(
                "SELECT project FROM batches WHERE path=?", (str(path),)
            ).fetchone()
            if previous and previous["project"] != key:
                raise WorkspaceError("这个队列已关联另一个测试项目", 409)
            db.execute(
                "INSERT INTO batches(path,project,source,title) VALUES(?,?,?,COALESCE(?,'')) "
                "ON CONFLICT(path) DO UPDATE SET source=excluded.source,title=COALESCE(?,batches.title)",
                (str(path), key, source, title, title),
            )

    @staticmethod
    def bug_row(db, key, bug):
        row = db.execute(BUG_ROWS + " AND bugs.id=?", (key, bug)).fetchone()
        if row is None:
            raise WorkspaceError("找不到该项目中的 Bug 草稿", 404)
        return Store.decode_bug(row)

    @staticmethod
    def decode_bug(row):
        result = dict(row)
        result["draft"] = json.loads(result["draft"])
        result["diagnostics"] = json.loads(result["diagnostics"])
        result["declined"] = bool(result["declined"])
        result["needs_review"] = bool(result["needs_review"])
        result["source"] = (
            json.loads(result["source"]) if result["source"].startswith("{") else None
        )
        result["saved"] = result["revision"] > 0 or bool(
            (result["source"] or {}).get("finding")
            and result["draft"]["title"].strip()
            and result["draft"]["body"].strip()
        )
        return result

    @staticmethod
    def bug_list(db, key):
        return [
            Store.decode_bug(row)
            for row in db.execute(BUG_ROWS + " ORDER BY bugs.updated DESC", (key,))
        ]

    def bug(self, key, bug):
        """读取最新保存版本及提交状态。"""
        with self.connection() as db:
            return self.bug_row(db, key, bug)

    def bugs(self, key):
        """列出项目中持续追加的 Bug，包括未提交和已提交。"""
        with self.connection() as db:
            return self.bug_list(db, key)

    def task_bugs(self, key, queue, task):
        """只取当前任务的关联 Bug，用于任务详情中的快捷入口。"""
        with self.connection() as db:
            rows = db.execute(
                BUG_ROWS + " AND json_extract(CASE WHEN json_valid(bugs.source) "
                "THEN bugs.source END,'$.queue')=? AND json_extract(CASE WHEN json_valid(bugs.source) "
                "THEN bugs.source END,'$.task')=? ORDER BY bugs.updated DESC",
                (key, queue, task),
            )
            return [self.decode_bug(row) for row in rows]

    def task_bug_summaries(self, key):
        """只读取任务列表关联和状态所需字段。"""
        with self.connection() as db:
            rows = db.execute(
                "SELECT bugs.number,bugs.source,bugs.declined,bugs.needs_review,"
                "submissions.phase FROM bugs "
                "LEFT JOIN submissions ON submissions.bug=bugs.id WHERE bugs.project=?",
                (key,),
            )
            bugs = {}
            for row in rows:
                if row["number"] is None:
                    continue
                if row["declined"]:
                    status = "不采纳"
                elif row["phase"] == "verified":
                    status = "已提交"
                elif row["needs_review"] or row["phase"]:
                    status = "待核对"
                else:
                    status = "草稿"
                bugs[row["number"]] = {
                    "number": row["number"],
                    "source": json.loads(row["source"]) if row["source"].startswith("{") else {},
                    "status": status,
                }
            for row in db.execute(
                "SELECT number,json_extract(record,'$.state') AS state FROM issues "
                "WHERE project=? AND number IS NOT NULL", (key,)
            ):
                status = "不采纳" if row["state"] == "不采纳" else "已提交"
                bugs.setdefault(row["number"], {"number": row["number"], "source": {}, "status": status})
            return list(bugs.values())

    def new_bug(self, key, *, source=None, title="", body=None, diagnostics=None):
        """导入 Runner 初稿，保留同一来源的已有修订。"""
        if source and not source.get("finding"):
            source = {**source, "manual": uuid.uuid4().hex}
        with self.connection(write=True) as db:
            project = self.project_row(db, key)
            origin = dump(source) if source else "manual:" + uuid.uuid4().hex
            existing = db.execute(
                "SELECT id FROM bugs WHERE project=? AND source=?", (key, origin)
            ).fetchone()
            if existing:
                item = self.bug_row(db, key, existing["id"])
                if diagnostics and diagnostics != item["diagnostics"]:
                    if item["revision"] == 0 and not item["phase"] and body is not None:
                        initial_draft = {**item["draft"], "title": title, "body": body}
                        db.execute(
                            "UPDATE revisions SET draft=? WHERE bug=? AND revision=0",
                            (dump(initial_draft), item["id"]),
                        )
                    db.execute(
                        "UPDATE bugs SET diagnostics=? WHERE id=?",
                        (dump(diagnostics), item["id"]),
                    )
                    return self.bug_row(db, key, item["id"])
                return item
            bug = "b-" + uuid.uuid4().hex[:16]
            current = current_time()
            draft = {
                "title": title,
                "body": project["template"] if body is None else body,
                "assignee": "",
                "priority": None,
            }
            db.execute(
                "INSERT INTO bugs(id,project,source,updated,number,diagnostics) VALUES(?,?,?,?,?,?)",
                (bug, key, origin, current, self.next_bug_number(db, key), dump(diagnostics or {})),
            )
            db.execute("INSERT INTO revisions VALUES(?,0,?,?)", (bug, dump(draft), current))
        return self.bug(key, bug)

    def save_bug(self, key, bug, revision, draft, *, reference_version=None):
        """显式保存下一版本。同一份草稿在提交开始后保留原稿。"""
        title = required_text(draft.get("title"), "标题", 250).strip()
        if "\n" in title or "\r" in title:
            raise WorkspaceError("标题请写在一行内")
        body = required_text(draft.get("body"), "正文", 200000)
        assignment = bug_assignment(draft)
        with self.connection(write=True) as db:
            row = self.bug_row(db, key, bug)
            if row["revision"] != revision:
                raise WorkspaceError("草稿已被保存为其他版本，请对照最新稿", 409)
            check_reference_version(row, reference_version)
            if row["phase"]:
                raise WorkspaceError("该 Bug 已进入提交记录，原稿保留用于回查", 409)
            current = current_time()
            saved = {"title": title, "body": body, **assignment}
            db.execute(
                "INSERT INTO revisions VALUES(?,?,?,?)", (bug, revision + 1, dump(saved), current)
            )
            db.execute(
                "UPDATE bugs SET revision=?,updated=? WHERE id=?", (revision + 1, current, bug)
            )
        return self.bug(key, bug)

    def save_asset(self, key, content):
        """以图片哈希保存在项目目录，同图可重复引用。"""
        self.project(key)
        mime, _ = validate_image(content)
        digest = sha(content)
        directory = self.directory / "assets" / key
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / digest
        if not path.exists():
            temporary = directory / uuid.uuid4().hex
            try:
                temporary.write_bytes(content)
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
        with self.connection(write=True) as db:
            db.execute("INSERT OR IGNORE INTO assets VALUES(?,?,?)", (key, digest, mime))
        return digest

    def asset(self, key, digest):
        """按本项目的图片记录读取文件及实际图片类型。"""
        if not SHA.fullmatch(digest):
            raise WorkspaceError("图片不存在", 404)
        with self.connection() as db:
            row = db.execute(
                "SELECT mime FROM assets WHERE project=? AND sha=?", (key, digest)
            ).fetchone()
        path = self.directory / "assets" / key / digest
        if row is None or not path.is_file():
            raise WorkspaceError("图片不存在", 404)
        return path, row["mime"]

    def check_saved(self, key, bug, revision, *, reference_version=None):
        """核验最新保存版本，已导入的完整 Bug 可直接使用其初稿。"""
        item = self.bug(key, bug)
        if item["declined"]:
            raise WorkspaceError("该 Bug 已标为不采纳，请先恢复采纳", 409)
        if type(revision) is not int or not item["saved"] or item["revision"] != revision:
            raise WorkspaceError("请先保存草稿，再提交当前保存版本", 409)
        check_reference_version(item, reference_version)
        if item["phase"]:
            raise WorkspaceError("已有提交记录，请查看结果或回查", 409)
        return item

    def claim(self, key, bug, revision, folder, config, draft):
        """在远端操作前独占登记这条 Bug 的提交尝试。"""
        with self.connection(write=True) as db:
            item = self.bug_row(db, key, bug)
            if item["declined"]:
                raise WorkspaceError("该 Bug 已标为不采纳，请先恢复采纳", 409)
            if item["revision"] != revision or item["draft"] != draft or item["phase"]:
                raise WorkspaceError("草稿版本或提交状态已变化，请重新读取", 409)
            if self.project_row(db, key)["config"] != config:
                raise WorkspaceError("Gitee 项目配置已变化，请重新核对提交目标", 409)
            db.execute(
                "INSERT INTO submissions(bug,revision,phase,folder,updated) VALUES(?,?,?,?,?)",
                (bug, revision, "submitting", str(folder), current_time()),
            )

    def set_declined(self, key, bug, declined):
        """标记本地草稿是否采纳，与提交占用互斥。"""
        if type(declined) is not bool:
            raise WorkspaceError("请指定是否不采纳")
        with self.connection(write=True) as db:
            item = self.bug_row(db, key, bug)
            if item["phase"]:
                raise WorkspaceError("已有提交记录，不能变更采纳状态", 409)
            if item["declined"] != declined:
                db.execute(
                    "UPDATE bugs SET declined=?,updated=? WHERE id=?",
                    (int(declined), current_time(), bug),
                )
            return self.bug_row(db, key, bug)

    def set_needs_review(self, key, bug, needs_review):
        """在本机标记草稿待核对，保留草稿版本及提交结果。"""
        if type(needs_review) is not bool:
            raise WorkspaceError("请指定是否待核对")
        with self.connection(write=True) as db:
            item = self.bug_row(db, key, bug)
            if item["phase"] or item["declined"]:
                raise WorkspaceError("请在可编辑的草稿上修改待核对标记", 409)
            if item["needs_review"] != needs_review:
                db.execute(
                    "UPDATE bugs SET needs_review=?,updated=? WHERE id=?",
                    (int(needs_review), current_time(), bug),
                )
            return self.bug_row(db, key, bug)

    def set_submission(self, key, bug, phase, *, issue=None, error=None):
        """将远端核查结果和已回读 Bug 在同一个本机事务内写入。"""
        with self.connection(write=True) as db:
            self.bug_row(db, key, bug)
            db.execute(
                "UPDATE submissions SET phase=?, issue_id=COALESCE(?,issue_id), error=?,updated=? "
                "WHERE bug=?",
                (phase, issue["id"] if issue else None, error, current_time(), bug),
            )
            if issue:
                self.upsert_issue(db, key, issue)

    def submission(self, key, bug):
        """读取本项目任务的提交账本位置。"""
        with self.connection() as db:
            self.bug_row(db, key, bug)
            row = db.execute("SELECT * FROM submissions WHERE bug=?", (bug,)).fetchone()
            if row is None:
                raise WorkspaceError("这条 Bug 尚未提交", 409)
            return dict(row)

    @staticmethod
    def upsert_issue(db, key, issue):
        existing = db.execute(
            "SELECT number,description_draft,state_draft FROM issues WHERE project=? AND id=?",
            (key, issue["id"]),
        ).fetchone()
        number = existing["number"] if existing else Store.issue_bug_number(db, key, issue["id"])
        db.execute(
            "INSERT INTO issues(project,id,record,number) VALUES(?,?,?,?) ON CONFLICT(project,id) "
            "DO UPDATE SET record=excluded.record WHERE issues.record<>excluded.record",
            (key, issue["id"], dump(issue), number),
        )
        draft_json = existing["description_draft"] if existing else None
        draft = json.loads(draft_json) if draft_json else None
        if draft and same_issue_body(draft["body"], issue["body"]):
            db.execute(
                "UPDATE issues SET description_draft=NULL WHERE project=? AND id=?",
                (key, issue["id"]),
            )
        state_draft = json.loads(existing["state_draft"] or "null") if existing else None
        if state_draft and state_draft["state"]["id"] == issue.get("state_id"):
            db.execute(
                "UPDATE issues SET state_draft=NULL WHERE project=? AND id=?", (key, issue["id"])
            )

    def sync_issues(self, key, config, issues, prior):
        """一次更新清单、状态与成功读取的评论，保留并发修改与本地编辑。"""
        count = new_comments = 0
        comment_failures, skipped = [], []
        with self.connection(write=True) as db:
            if self.project_row(db, key)["config"] != config:
                raise WorkspaceError("Gitee 绑定已修改，请重新同步", 409)
            seen = {record["id"] for record, _ in issues}
            rows = {
                row["id"]: row for row in db.execute("SELECT * FROM issues WHERE project=?", (key,))
            }
            current = {issue: self.decode_issue(row) for issue, row in rows.items()}
            for issue in (prior.keys() & current.keys()) - seen:
                previous = current[issue]
                if previous["in_parent"] is False:
                    continue
                if self._changed_issue_cache(previous, prior[issue]):
                    skipped.append(issue)
                    continue
                record = json.loads(rows[issue]["record"])
                self.upsert_issue(db, key, {**record, "in_parent": False})
            for record, comments in sorted(issues, key=lambda result: result[0]["id"]):
                issue = record["id"]
                previous = current.get(issue, {})
                if self._changed_issue_cache(previous, prior.get(issue, {})):
                    skipped.append(issue)
                    continue
                self.upsert_issue(db, key, record)
                count += 1
                if comments is None:
                    comment_failures.append(issue)
                else:
                    new_comments += self._cache_issue_comments(
                        db, key, issue, previous.get("comments", []), comments
                    )
            db.execute("UPDATE projects SET synced_at=? WHERE id=?", (current_time(), key))
        return {
            "count": count,
            "new_comments": new_comments,
            "comment_failures": comment_failures,
            "skipped": skipped,
        }

    @staticmethod
    def _changed_issue_cache(current, previous):
        fields = ("body", "remote_updated", "state", "state_id", "in_parent", "comments")
        return any(current.get(field) != previous.get(field) for field in fields)

    @staticmethod
    def _cache_issue_comments(db, key, issue, previous, comments):
        if comments == previous:
            return 0
        db.execute(
            "UPDATE issues SET comments=? WHERE project=? AND id=?", (dump(comments), key, issue)
        )
        known = {comment["id"] for comment in previous}
        return sum(comment["id"] not in known for comment in comments)

    def issues(self, key):
        """返回项目的远端缓存和独立的本地跟进信息。"""
        with self.connection() as db:
            return self.issue_list(db, key)

    def cache_issue_details(self, key, config, results):
        """一次刷新项目缓存，保留本地编辑和回查期间更新的条目。"""
        checked, failed = [], []
        new_comments = 0
        with self.connection(write=True) as db:
            if self.project_row(db, key)["config"] != config:
                raise WorkspaceError("Gitee 绑定已修改，请重新同步", 409)
            for previous, record, comments in results:
                issue = previous["id"]
                if record is None:
                    failed.append(issue)
                    continue
                current = self.issue_row(db, key, issue)
                if self._changed_issue_cache(current, previous):
                    failed.append(issue)
                    continue
                self.upsert_issue(db, key, record)
                new_comments += self._cache_issue_comments(
                    db, key, issue, current["comments"], comments
                )
                checked.append(issue)
        return {"checked": checked, "failed": failed, "new_comments": new_comments}

    @staticmethod
    def issue_list(db, key):
        rows = db.execute("SELECT * FROM issues WHERE project=? ORDER BY id DESC", (key,))
        return [Store.decode_issue(row) for row in rows]

    @staticmethod
    def decode_issue(row):
        """将远端快照和本地跟进、描述及状态草稿一起返回。"""
        record = json.loads(row["record"])
        draft = json.loads(row["description_draft"] or "null")
        if draft and same_issue_body(draft["body"], record["body"]):
            draft = None
        return {
            **record,
            "list_number": row["number"],
            "tracking": json.loads(row["tracking"]),
            "description_draft": draft,
            "state_draft": json.loads(row["state_draft"] or "null"),
            "comments": json.loads(row["comments"]),
        }

    @staticmethod
    def issue_row(db, key, issue):
        """读取当前项目下指定 Gitee Bug。"""
        row = db.execute("SELECT * FROM issues WHERE project=? AND id=?", (key, issue)).fetchone()
        if row is None:
            raise WorkspaceError("找不到该项目的 Gitee Bug", 404)
        return Store.decode_issue(row)

    def issue(self, key, issue):
        """读取已缓存的单条 Gitee Bug。"""
        with self.connection() as db:
            return self.issue_row(db, key, issue)

    def save_issue_description(self, key, issue, base_body, body, revision):
        """保存本地待推送描述，版本有变化时保留双方编辑。"""
        body = required_text(body, "描述", 200000)
        if not isinstance(base_body, str) or len(base_body) > 200000:
            raise WorkspaceError("请先读取要编辑的 Gitee 原文")
        with self.connection(write=True) as db:
            current = self.issue_row(db, key, issue)
            draft = current["description_draft"] or {}
            if draft.get("revision") != revision:
                raise WorkspaceError("本地草稿已有新版本，请复制你的编辑后重新打开并合并", 409)
            saved = None
            if not same_issue_body(body, current["body"]):
                saved = dump({"base_body": base_body, "body": body, "revision": uuid.uuid4().hex})
            db.execute(
                "UPDATE issues SET description_draft=? WHERE project=? AND id=?",
                (saved, key, issue),
            )
            return self.issue_row(db, key, issue)

    def save_issue_state(self, key, issue, base, state, revision):
        """暂存目标状态，保留选择时核对的远端状态。"""
        with self.connection(write=True) as db:
            current = self.issue_row(db, key, issue)
            if current.get("in_parent") is False:
                raise WorkspaceError("该 Bug 已移出当前父项，请重新同步", 409)
            current_draft = current["state_draft"] or {}
            if current_draft.get("revision") != revision or (
                current.get("state_id") is not None and current["state_id"] != base
            ):
                raise WorkspaceError("Bug 状态已有变化，请核对后重新选择", 409)
            saved = (
                None
                if state["id"] == base
                else dump(
                    {
                        "base": base,
                        "state": state,
                        "revision": uuid.uuid4().hex,
                    }
                )
            )
            db.execute(
                "UPDATE issues SET state_draft=? WHERE project=? AND id=?", (saved, key, issue)
            )
            return self.issue_row(db, key, issue)

    def advance_issue_state(self, db, key, issue, revision, base):
        """记录中转已回读，保留同一草稿的目标供失败后接续。"""
        draft = self.issue_row(db, key, issue)["state_draft"]
        if draft and draft["revision"] == revision:
            draft["base"] = base
            db.execute(
                "UPDATE issues SET state_draft=? WHERE project=? AND id=?",
                (dump(draft), key, issue),
            )

    def track(self, key, issue, state, owner):
        """修改本地跟进状态和负责人。"""
        if state not in {"", "待处理", "跟进中", "待核对", "待复测", "已关闭"}:
            raise WorkspaceError("本地跟进状态无效")
        if not isinstance(owner, str) or len(owner) > 100:
            raise WorkspaceError("跟进人最多 100 字")
        with self.connection(write=True) as db:
            updated = db.execute(
                "UPDATE issues SET tracking=? WHERE project=? AND id=?",
                (dump({"state": state, "owner": owner.strip()}), key, issue),
            )
            if not updated.rowcount:
                raise WorkspaceError("找不到该项目的 Gitee Bug", 404)

    def images_for(self, key, body):
        """找到正文实际引用的项目图片并整理成 Gitee 提交引擎需要的映射。"""
        mapping = []
        for token in dict.fromkeys(span["token"] for span in image_spans(body)):
            if token.startswith("runner-asset:"):
                path, _ = self.asset(key, token.removeprefix("runner-asset:"))
                mapping.append({"token": token, "path": str(path)})
            else:
                from .gitee_bug import public_image_url

                public_image_url(token)
                mapping.append({"token": token, "url": token})
        return mapping
