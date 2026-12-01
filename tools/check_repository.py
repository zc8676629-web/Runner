"""检查待提交的 Git 内容，阻止本机状态、私人路径和缺失产品依赖进入仓库。

默认检查暂存区，读取 Git blob 而非工作区文件，不联网、不读取 local/ 凭据。
输出只含相对文件名和错误代号；历史采集证明不等于接收方的执行授权。
"""

import argparse
import json
import posixpath
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRIVATE_PARTS = {
    "local",
    "node_modules",
    ".venv",
    "__pycache__",
    ".workbuddy",
    ".idea",
    ".vscode",
    ".pytest_cache",
    ".ruff_cache",
    "project-data",
    "queues",
}
PRIVATE_NAMES = {"auth.json", "browser-session.json", "invitation.json", "cpolar.yml"}
PRIVATE_PATH = re.compile(
    rb"/Users/(?!example/|username/|receiver/|USER/)[A-Za-z0-9_.-]+/"
    rb"|/(?:private/)?var/folders/[A-Za-z0-9_-]+/"
    rb"|[A-Za-z]:\\Users\\(?!example\\)[A-Za-z0-9_.-]+\\"
)
SECRET = re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")


def staged_files(root):
    """批量读取 index 的确切字节；不读取未暂存内容，不改变 index。"""
    result = subprocess.run(
        ["git", "ls-files", "--stage", "-z"],
        cwd=root,
        capture_output=True,
        check=True,
    )
    entries = []
    for entry in result.stdout.split(b"\0"):
        if not entry:
            continue
        metadata, name = entry.split(b"\t", 1)
        mode, digest, stage = metadata.split()
        if stage != b"0":
            raise ValueError("UNMERGED_INDEX")
        entries.append((name.decode(), mode, digest))
    result = subprocess.run(
        ["git", "cat-file", "--batch"],
        cwd=root,
        capture_output=True,
        check=True,
        input=b"\n".join(entry[2] for entry in entries) + b"\n",
    )
    content, offset = {}, 0
    for name, mode, _digest in entries:
        end = result.stdout.index(b"\n", offset)
        header = result.stdout[offset:end].split()
        if len(header) != 3 or header[1] != b"blob":
            raise ValueError("INDEX_BLOB_UNAVAILABLE")
        size = int(header[2])
        start = end + 1
        content[name] = (mode, result.stdout[start : start + size])
        offset = start + size + 1
    return content


def inspect_files(files):
    """对候选源码执行产品完整性和隐私检查，返回有界、不含原文的错误列表。"""
    failures = []

    def fail(name, code):
        failures.append({"path": name, "code": code})

    for name, (mode, raw) in files.items():
        path = Path(name)
        if (
            set(path.parts) & PRIVATE_PARTS
            or path.name in PRIVATE_NAMES
            or path.suffix in {".key", ".pem", ".pfx", ".log", ".zip", ".pyc"}
            or (path.name.startswith(".env") and path.name != ".env.example")
            or path.parts[:2] == ("action-library", "versions")
            or path.name == "project-location.json"
        ):
            fail(name, "PRIVATE_RUNTIME_FILE")
        if mode == b"120000":
            target = Path(raw.decode())
            normalized = Path(posixpath.normpath(str(path.parent / target))).as_posix()
            if target.is_absolute() or normalized.startswith("../") or normalized not in files:
                fail(name, "EXTERNAL_OR_BROKEN_SYMLINK")
        if PRIVATE_PATH.search(raw):
            fail(name, "PERSONAL_ABSOLUTE_PATH")
        if SECRET.search(raw):
            fail(name, "PRIVATE_KEY_CONTENT")
        if name.startswith("execution-runtime/projects/") and name.endswith("/project.json"):
            try:
                value = json.loads(raw)
                if any(value.get("jev_runtime", {}).values()):
                    fail(name, "SHARED_PROJECT_HAS_LOCAL_RUNTIME")
                if Path(value.get("workspace", "")).is_absolute():
                    fail(name, "ABSOLUTE_PRODUCT_WORKSPACE")
            except (ValueError, TypeError):
                fail(name, "INVALID_PROJECT_JSON")
        if name == "action-library/current-runtime.json":
            value = json.loads(raw)
            if any(value.get(key) for key in ("version", "registry", "release")):
                fail(name, "SHARED_RUNTIME_POINTER_CONFIGURED")
    registry = "action-library/products.json"
    try:
        products = json.loads(files[registry][1])["products"]
        for name in files:
            parts = Path(name).parts
            if (
                len(parts) > 3
                and parts[:2]
                in {
                    ("execution-runtime", "products"),
                    ("execution-runtime", "projects"),
                    ("action-library", "products"),
                }
                and parts[2] not in products
            ):
                fail(name, "UNREGISTERED_PRODUCT_CONTENT")
        for product, value in products.items():
            required = [
                "execution-runtime/products/" + product + "/actions.py",
                "execution-runtime/products/" + product + "/adapter.py",
                "execution-runtime/projects/" + product + "/project.json",
                "action-library/" + value["index"],
            ]
            for name in required:
                if name not in files:
                    fail(name, "REGISTERED_PRODUCT_DEPENDENCY_MISSING")
    except (KeyError, ValueError, TypeError):
        fail(registry, "INVALID_PRODUCT_DIRECTORY")
    return failures


def main():
    """核验当前仓库暂存区；失败时拒绝提交，不执行修复或远端操作。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--staged", action="store_true", help="明确检查暂存区（默认）")
    parser.parse_args()
    files = staged_files(ROOT)
    failures = inspect_files(files)
    print(
        json.dumps(
            {
                "status": "FAIL" if failures else "PASS",
                "files": len(files),
                "failures": failures,
                "remote_writes": 0,
                "credential_content_read": False,
            },
            ensure_ascii=False,
        )
    )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
