"""按文件最后写入时间清理 Runner 本机执行证据；工作台启动和运行期间共用同一策略。"""

import errno
import json
import os
import re
import shutil
import stat
import subprocess
import time
from pathlib import Path

RETENTION_SECONDS = 72 * 3600
SWEEP_INTERVAL = 15 * 60
SKIP = {
    "node_modules",
    "site-packages",
    "__pycache__",
    "vendor",
    "inputs",
    "bug-drafts",
    "workbench",
    "workbench-python",
    "workbench-ui",
    "action-library",
    "current-runtimes",
    "native-downloads",
    "review-artifacts",
    "releases",
    "release",
}
CAPTURE_EXTENSIONS = {
    ".json",
    ".jsonl",
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".gif",
    ".webm",
    ".mp4",
    ".har",
    ".trace",
    ".log",
    ".html",
    ".txt",
    ".zip",
}
BUG_CAPTURE = re.compile(r"\d{6}-[a-f\d]{8}(?:-problem\.json|\.jpg(?:\.json)?)$")
QUEUE_RECORDS = {
    "queue.json",
    "queue.lock",
    "runner.lock",
    "queue-heartbeat.json",
    "plan.json",
    "state.json",
    "result.json",
    "authorization.json",
    "execution-heartbeat.json",
    "expectation-results.json",
    "bug-draft-results.json",
    "manifest.json",
}
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def prune_evidence(roots, *, apply=False, now=None):
    """只处理证据文件及已结束执行的原始日志；不跟随软链接，不动队列、结果和 Bug 正文。"""
    timestamp = time.time() if now is None else now
    cutoff = timestamp - RETENTION_SECONDS
    report = {"checked_at": timestamp, "cutoff": cutoff, "files": 0, "bytes": 0, "errors": 0}

    def on_error(error):
        if not isinstance(error, FileNotFoundError):
            report["errors"] += 1

    def expire(fd, name, *, network_file=None):
        if name in QUEUE_RECORDS:
            return
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_mtime > cutoff:
                return
            if network_file is not None and shutil.which("lsof"):
                # 低流量网络会话可能数天没有事件，写入器关闭后再回收此文件。
                check = subprocess.run(
                    ["lsof", "-nP", "-t", "--", str(network_file)],
                    capture_output=True,
                    timeout=8,
                    check=False,
                )
                if check.returncode != 1 or check.stderr:
                    return
            if apply:
                current = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if (current.st_ino, current.st_mtime_ns) != (info.st_ino, info.st_mtime_ns):
                    return
                os.unlink(name, dir_fd=fd)
            report["files"] += 1
            report["bytes"] += info.st_size
        except subprocess.TimeoutExpired:
            report["errors"] += 1
        except OSError as error:
            on_error(error)

    def clean_tree(parent, name, path, *, bugs=False, nested=False, case_packet=False):
        try:
            child = os.open(name, DIRECTORY, dir_fd=parent)
        except OSError as error:
            on_error(error)
            return
        try:
            # 逐层打开真实目录；即使文件树正在变化也不会沿链接越出证据根。
            if QUEUE_RECORDS.intersection(os.listdir(child)):
                return
            old_directory = os.fstat(child).st_mtime <= cutoff
            with os.scandir(child) as entries:
                for entry in entries:
                    if entry.name.startswith(".") or entry.name in SKIP:
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if not bugs:
                            clean_tree(
                                child,
                                entry.name,
                                path / entry.name,
                                nested=True,
                                case_packet=case_packet,
                            )
                        continue
                    capture = (
                        BUG_CAPTURE.fullmatch(entry.name)
                        if bugs
                        else Path(entry.name).suffix.lower() in CAPTURE_EXTENSIONS
                    )
                    if capture or (case_packet and re.fullmatch(r"[0-9a-f]{64}\.md", entry.name)):
                        network = (
                            path / entry.name
                            if name == "network-evidence" and entry.name.endswith(".jsonl")
                            else None
                        )
                        expire(child, entry.name, network_file=network)
            if nested and apply and old_directory:
                try:
                    os.rmdir(name, dir_fd=parent)
                except OSError as error:
                    if error.errno not in {errno.ENOTEMPTY, errno.EEXIST}:
                        on_error(error)
        except OSError as error:
            on_error(error)
        finally:
            os.close(child)

    scanned = []
    for root in sorted(set(map(Path, roots)), key=lambda p: len(p.parts)):
        if not root.is_dir() or root.is_symlink() or any(root.is_relative_to(p) for p in scanned):
            continue
        scanned.append(root)
        for path, dirs, files, fd in os.fwalk(root, onerror=on_error):
            folder = Path(path)
            if ("manifest.json" in files and "run.py" in files) or ".git" in dirs:
                dirs.clear()
                continue
            run = "plan.json" in files and "state.json" in files
            dirs[:] = [d for d in dirs if not d.startswith((".", "release-")) and d not in SKIP]
            for name in list(dirs):
                # 执行目录由计划和状态识别；工作区中的任意目录名不能赋予清理权限。
                spool = name in {"runner-evidence", "network-evidence"}
                run_capture = run and name in {
                    "evidence",
                    "case-evidence",
                    "bugs",
                    "screenshots",
                    "recordings",
                    "traces",
                }
                if not spool and not run_capture:
                    continue
                dirs.remove(name)
                if not os.path.islink(folder / name):
                    clean_tree(
                        fd,
                        name,
                        folder / name,
                        bugs=name == "bugs",
                        case_packet=name == "case-evidence",
                    )
            if run and "result.json" in files:
                # 未核清送达结果时队列仍需原始事件来对账。
                for name in ("stdout.log", "events.jsonl"):
                    if name not in files:
                        continue
                    try:
                        if os.stat(name, dir_fd=fd, follow_symlinks=False).st_mtime > cutoff:
                            continue
                        if name == "events.jsonl":
                            with (folder / "result.json").open(encoding="utf-8") as stream:
                                if json.load(stream).get("status") != "completed":
                                    continue
                        expire(fd, name)
                    except (ValueError, AttributeError):
                        continue
                    except OSError as error:
                        on_error(error)
    return report
