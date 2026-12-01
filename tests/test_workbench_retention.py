"""核验今日批次口径、证据到期边界和本机删除范围。"""

import os
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from dashboard_data import batch_activity
from dashboard_labels import batch_title
from workbench.retention import RETENTION_SECONDS, prune_evidence


def test_date_comes_from_actual_run_even_in_older_folder():
    finished = "2026-11-19T16:01:00+00:00"
    modified = datetime.fromisoformat("2026-11-21T00:10:00+08:00").timestamp()
    activity = batch_activity([{"status": "completed", "finished": finished}], modified, "20261118")
    assert activity == datetime.fromisoformat(finished).timestamp()
    assert batch_title("20261118/queue", "检查页面", [], activity) == "检查页面 · 11月20日 00:01"
    assert batch_activity([{"status": "ready"}], modified, "old") == modified


def test_expiry_uses_each_file_and_protects_links_inputs_and_results(tmp_path):
    root = tmp_path / "local"
    now = 1_800_000_000
    cutoff = now - RETENTION_SECONDS

    def put(relative, mtime=cutoff - 10, value="test"):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
        os.utime(path, (mtime, mtime))
        return path

    run = "batch/runs/test/"
    expired = [
        put(run + "evidence/steps/raw.json"),
        put(run + "bugs/122344-1122aabb.jpg"),
        put(run + "events.jsonl"),
        put(run + "stdout.log"),
        put(run + "case-evidence/test/" + "a" * 64 + ".md"),
        put("browser-evidence/runner-evidence/id/raw.jpg"),
    ]
    keep = [
        put(run + "state.json"),
        put(run + "plan.json"),
        put(run + "result.json", value='{"status":"completed"}'),
        put(run + "evidence/steps/new.json", cutoff + 1),
        put(run + "bugs/草稿.md"),
        put("workbench/assets/project/bug.jpg"),
        put("browser-evidence/.uploads/material.jpg"),
        put("batch/release-old/runner/evidence/original.png"),
        put("user-files/original.png"),
        put("evidence-legacy/requirements.json"),
        put("unrelated/evidence/document.txt"),
        put("blocked/plan.json"),
        put("blocked/state.json"),
        put("blocked/events.jsonl"),
        put("blocked/result.json", value='{"status":"blocked"}'),
    ]
    (root / run / "evidence/from-outside").symlink_to(keep[7].parent)
    (root / run / "evidence/linked.jpg").symlink_to(keep[7])
    assert prune_evidence([root], now=now)["files"] == len(expired)
    result = prune_evidence([root, root / "batch/runs"], now=now, apply=True)
    assert result["errors"] == 0 and result["files"] == len(expired)
    assert not any(p.exists() for p in expired)
    assert all(p.exists() for p in keep)
    assert (root / run / "evidence/linked.jpg").is_symlink()
    assert prune_evidence([root], now=now, apply=True)["files"] == 0


def test_batch_with_evidence_in_name_keeps_queue_and_task_state(tmp_path):
    for name in ("forecast-evidence", "evidence-legacy", "evidence"):
        batch = tmp_path / name
        batch.mkdir()
        for file in ("queue.json", "queue.lock", "runner.lock"):
            path = batch / file
            path.write_text("{}")
            os.utime(path, (20, 20))
        prune_evidence([tmp_path], now=1_800_000_000, apply=True)
        assert all((batch / file).exists() for file in ("queue.json", "queue.lock", "runner.lock"))
