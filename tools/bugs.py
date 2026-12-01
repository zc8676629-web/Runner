"""使用原 Bug 草稿引擎生成独立文件，再事务追加本批集中清单。

以稳定发现ID及对象URL去重，保留用户编辑与首次问题，不访问Gitee或浏览器。
"""

import argparse
import fcntl
import hashlib
import json
import os
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def append_finding(finding, output):
    """先生成经校验的独立草稿，集中正文与去重标记在同一个原子文件内提交。"""
    sys.path.insert(0, str(ROOT / "execution-runtime"))
    from runner_core.bug_drafts import write_draft
    from runner_core.projects import finding_identity

    output = Path(output).resolve()
    draft = write_draft(finding, output)
    key = hashlib.sha256(
        json.dumps(
            {
                "id": finding["id"],
                "url": finding_identity(finding)["url"],
                "project": finding.get("project_id", "example"),
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()
    marker = "<!-- runner-finding:" + key + " -->"
    summary = output / "Bug问题清单.md"
    with (output / ".summary.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        existing = summary.read_text() if summary.exists() else "# Bug问题清单\n\n"
        if marker in existing:
            return {"status": "ALREADY_RECORDED", "draft": draft, "summary": str(summary)}
        body = Path(draft["path"]).read_text()
        content = (
            existing.rstrip()
            + "\n\n\n---\n\n"
            + marker
            + "\n\n## "
            + finding["id"]
            + " "
            + finding["title"]
            + "\n\n"
            + body
            + "\n"
        )
        temporary = summary.with_name(summary.name + "." + uuid.uuid4().hex + ".tmp")
        try:
            with temporary.open("w", encoding="utf-8") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, summary)
        finally:
            temporary.unlink(missing_ok=True)
    return {"status": "APPENDED", "draft": draft, "summary": str(summary), "remote_writes": 0}


def main(argv=None):
    """追加已经审核的发现，或维护已登记问题的参考稿。"""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    append = commands.add_parser("append", help="追加已审核的结构化发现")
    append.add_argument("--finding", type=Path, required=True)
    append.add_argument("--output", type=Path, required=True)
    reference = commands.add_parser("reference", help="更新现有问题的参考稿")
    reference.add_argument("--record", type=Path, required=True)
    reference.add_argument("--file", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "append":
            result = append_finding(json.loads(args.finding.read_text()), args.output)
        else:
            sys.path.insert(0, str(ROOT / "execution-runtime"))
            from runner_core.bug_reference import update_reference

            path = update_reference(args.record, json.loads(args.file.read_text()))
            result = {"status": "REFERENCE_UPDATED", "reference_path": str(path)}
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(
            json.dumps({"status": "BUG_INPUT_OR_STORAGE_ERROR", "error_type": type(error).__name__})
        )
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
