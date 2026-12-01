#!/usr/bin/env python3
"""Preserve existing Chrome/Playwright files without touching browser state.

Only downloads rows are read; cookies, URLs, headers and browser credentials are
never queried. Locked History databases are inspected through a private copy.
Stable unmatched artifact files are preserved, but never called completed downloads.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
FIELDS = (
    "id",
    "guid",
    "current_path",
    "target_path",
    "suggested_filename",
    "state",
    "received_bytes",
    "total_bytes",
)


def signature(path: Path):
    try:
        s = path.lstat()
        return (
            (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
            if stat.S_ISREG(s.st_mode)
            else None
        )
    except OSError:
        return None


def is_artifact(path: Path) -> bool:
    return path.is_absolute() and any(
        p.startswith("playwright-artifacts-") for p in path.parts[:-1]
    )


def canonical_source(path: Path) -> Path:
    # Normalize /tmp -> /private/tmp without following a leaf-file symlink.
    return path.parent.resolve() / path.name


def query_history(path: Path, filename=None):
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.2)
    try:
        conn.execute("PRAGMA query_only=ON")
        columns = {r[1] for r in conn.execute("PRAGMA table_info(downloads)")}
        fields = [f for f in FIELDS if f in columns]
        paths = [p for p in ("target_path", "current_path") if p in columns]
        if not paths:
            raise ValueError("downloads_path_columns_missing")
        if filename is not None:
            if not filename or Path(filename).name != filename or "\\" in filename:
                raise ValueError("exact_basename_required")
            suffix = "/" + filename
            where = " OR ".join(f'substr("{p}", -length(?)) = ?' for p in paths)
            sql = "SELECT " + ",".join(f'"{f}"' for f in fields) + " FROM downloads WHERE " + where
            params = [value for _ in paths for value in (suffix, suffix)]
            return [dict(zip(fields, row)) for row in conn.execute(sql, params)]
        where = " OR ".join(f'"{p}" LIKE ?' for p in paths)
        sql = "SELECT " + ",".join(f'"{f}"' for f in fields) + " FROM downloads WHERE " + where
        return [
            dict(zip(fields, row))
            for row in conn.execute(sql, ["%playwright-artifacts-%"] * len(paths))
        ]
    finally:
        conn.close()


def read_history(path: Path, filename=None):
    info = {"history_path": str(path), "method": "direct_readonly", "errors": []}
    try:
        return query_history(path, filename), info
    except (OSError, sqlite3.Error, ValueError) as error:
        info["errors"].append(type(error).__name__)
    info["method"] = "private_db_wal_shm_copy_readonly"
    source_files = [Path(str(path) + suffix) for suffix in ("", "-wal", "-shm")]
    for attempt in range(3):
        try:
            before = {str(p): signature(p) for p in source_files}
            if before[str(path)] is None:
                raise FileNotFoundError("history_missing")
            with tempfile.TemporaryDirectory(prefix="runner-history-readonly-") as tmp:
                os.chmod(tmp, 0o700)
                for p in source_files:
                    if before[str(p)] is not None:
                        shutil.copyfile(p, Path(tmp) / p.name)
                after = {str(p): signature(p) for p in source_files}
                if before != after:
                    info["errors"].append("history_changed_during_snapshot")
                    continue
                rows = query_history(Path(tmp) / path.name, filename)
            info["snapshot_attempt"] = attempt + 1
            return rows, info
        except (OSError, sqlite3.Error, ValueError) as error:
            info["errors"].append(type(error).__name__)
    info["method"] = "unavailable"
    return [], info


def original_name(rows, source: Path):
    for row in rows:
        if row.get("suggested_filename"):
            return safe_name(str(row["suggested_filename"])), "History.suggested_filename"
    for row in rows:
        for field in ("target_path", "current_path"):
            name = Path(str(row.get(field) or "")).name
            if name and not UUID.fullmatch(name) and not name.endswith(".crdownload"):
                return safe_name(name), "History." + field
    return safe_name(source.name), "unknown_original_name_preserve_source_basename"


def safe_name(value: str) -> str:
    name = value.replace("\\", "/").split("/")[-1]
    name = "".join(c for c in name if ord(c) >= 32 and ord(c) != 127)
    if name in ("", ".", ".."):
        return "unknown-name"
    return name.encode("utf-8")[:180].decode("utf-8", errors="ignore")


def sha256(path: Path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def preserve_file(source: Path, out: Path, expected, name: str):
    if signature(source) != expected:
        return {"status": "changed_before_copy"}
    stage = out / ".staging"
    stage.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix="copy-", dir=stage)
    tmp = Path(temporary)
    try:
        h = hashlib.sha256()
        count = 0
        source_fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(source_fd, "rb") as inp, os.fdopen(fd, "wb") as target:
            fd = -1
            s = os.fstat(inp.fileno())
            if (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns) != expected:
                return {"status": "changed_before_copy"}
            for block in iter(lambda: inp.read(1024 * 1024), b""):
                count += len(block)
                if count > expected[2]:
                    return {"status": "growing_during_copy"}
                target.write(block)
                h.update(block)
            target.flush()
            os.fsync(target.fileno())
        if signature(source) != expected or count != expected[2]:
            return {"status": "changed_during_copy"}
        digest = h.hexdigest()
        destination = out / "files" / digest / name
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.link(tmp, destination)  # Atomic no-overwrite publication.
        except FileExistsError:
            if (
                destination.is_symlink()
                or destination.stat().st_size != count
                or sha256(destination) != digest
            ):
                return {"status": "destination_conflict", "destination": str(destination)}
        return {
            "status": "preserved",
            "destination": str(destination),
            "sha256": digest,
            "size": count,
        }
    finally:
        if fd >= 0:
            os.close(fd)
        tmp.unlink(missing_ok=True)


def discover_roots(extra, rows):
    roots = set()
    for parent in {Path(tempfile.gettempdir()), Path("/tmp"), Path("/private/tmp")}:
        roots.update(
            p for p in parent.glob("playwright-artifacts-*") if p.is_dir() and not p.is_symlink()
        )
    for p in Path("/var/folders").glob("*/*/T/playwright-artifacts-*"):
        if p.is_dir() and not p.is_symlink():
            roots.add(p)
    roots.update(Path(p).absolute() for p in extra)
    for row in rows:
        for key in ("target_path", "current_path"):
            p = Path(str(row.get(key) or ""))
            if is_artifact(p):
                roots.update(
                    parent
                    for parent in p.parents
                    if parent.name.startswith("playwright-artifacts-")
                )
    return sorted({p.resolve() for p in roots if p.is_dir() and not p.is_symlink()})


def run(args):
    out = args.output.absolute()
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    rows, histories = [], []
    history_paths = args.history or [
        Path.home() / "Library/Application Support/Google/Chrome/Default/History"
    ]
    for history in history_paths:
        found, info = read_history(history.absolute())
        for row in found:
            row["history_path"] = str(history.absolute())
        rows.extend(found)
        histories.append(info)
    matches = {}
    for row in rows:
        for field in ("target_path", "current_path"):
            p = Path(str(row.get(field) or ""))
            if is_artifact(p):
                key = str(canonical_source(p))
                if row not in matches.setdefault(key, []):
                    matches[key].append(row)
    roots = discover_roots(args.artifact_root, rows)
    candidates = {}
    for root in roots:
        for base, dirs, files in os.walk(root, followlinks=False):
            dirs[:] = [d for d in dirs if not (Path(base) / d).is_symlink()]
            for name in files:
                p = canonical_source(Path(base) / name)
                candidates[str(p)] = signature(p)
    for path in matches:
        candidates.setdefault(path, signature(Path(path)))
    # A single stable-window sample for the whole batch, never per-file sleeps.
    total = sum(s[2] for s in candidates.values() if s)
    free = shutil.disk_usage(out).free
    print(
        json.dumps(
            {
                "phase": "space_check",
                "files": len(candidates),
                "source_bytes": total,
                "free_bytes": free,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    time.sleep(args.stability_seconds)
    records, copied = [], 0
    for path, sig in sorted(
        candidates.items(), key=lambda pair: (not bool(matches.get(pair[0])), pair[0])
    ):
        source = Path(path)
        related = matches.get(path, [])
        name, name_source = original_name(related, source)
        record = {
            "source": path,
            "original_name": name,
            "name_source": name_source,
            "source_size": sig[2] if sig else None,
            "history_records": related,
            "completion": "History.state=1"
            if related and all(r.get("state") == 1 for r in related)
            else "unverified_stable_artifact",
        }
        if sig is None:
            record["status"] = "missing_or_not_regular"
        elif signature(source) != sig:
            record["status"] = "growing_or_changed"
        elif related and any(r.get("state") != 1 for r in related):
            record["status"] = "history_not_completed"
        elif source.name.endswith((".crdownload", ".part", ".partial")):
            record["status"] = "partial_filename"
        elif sig[2] > args.max_file_bytes or copied + sig[2] > args.max_total_bytes:
            record["status"] = "size_limit_not_copied"
        elif shutil.disk_usage(out).free < sig[2] + args.reserve_bytes:
            record["status"] = "insufficient_free_space"
        else:
            record.update(preserve_file(source, out, sig, name))
            if record["status"] == "preserved":
                copied += record["size"]
        records.append(record)
    summary = {}
    for record in records:
        summary[record["status"]] = summary.get(record["status"], 0) + 1
    report = {
        "started_at_utc": args.started_at,
        "finished_at_utc": datetime.now(timezone.utc).isoformat(),
        "readonly_source": True,
        "source_deleted": False,
        "browser_actions": 0,
        "history": histories,
        "artifact_roots": [str(p) for p in roots],
        "space_before": {"source_bytes": total, "free_bytes": free},
        "limits": {
            "max_file_bytes": args.max_file_bytes,
            "max_total_bytes": args.max_total_bytes,
            "reserve_bytes": args.reserve_bytes,
        },
        "summary": summary,
        "preserved_bytes": copied,
        "records": records,
    }
    report_path = out / (
        "保全清单-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ") + ".json"
    )
    temporary = out / (".manifest-" + str(os.getpid()))
    temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, report_path)
    print(
        json.dumps(
            {"manifest": str(report_path), "summary": summary, "preserved_bytes": copied},
            ensure_ascii=False,
        )
    )
    return report


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--history",
        type=Path,
        action="append",
        help="Chrome History path; repeat for multiple profiles",
    )
    p.add_argument(
        "--artifact-root",
        action="append",
        default=[],
        help="Additional existing playwright-artifacts directory",
    )
    p.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).resolve().parents[2] / "local/chrome-download-backup",
    )
    p.add_argument("--stability-seconds", type=float, default=1.5)
    p.add_argument("--max-file-bytes", type=int, default=512 * 1024 * 1024)
    p.add_argument("--max-total-bytes", type=int, default=2 * 1024 * 1024 * 1024)
    p.add_argument("--reserve-bytes", type=int, default=256 * 1024 * 1024)
    return p


if __name__ == "__main__":
    options = parser().parse_args()
    if options.stability_seconds < 0 or any(
        getattr(options, k) <= 0 for k in ("max_file_bytes", "max_total_bytes", "reserve_bytes")
    ):
        raise SystemExit("invalid_limits")
    options.started_at = datetime.now(timezone.utc).isoformat()
    run(options)
