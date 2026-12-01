"""文件选择直接创建对象仍使用同一创建预算和上传预算，不运行浏览器。"""

import copy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from runner_core.operation_ledger import upload_count
from runner_core.validation import validate


def test_upload_creation_requires_explicit_effect_and_single_creation_budget(monkeypatch):
    """中性适配器证明公共入口允许声明的上传创建，拒绝隐含创建与多次创建。"""
    monkeypatch.setattr(
        "runner_core.projects.load_project",
        lambda _: SimpleNamespace(
            accepts_url=lambda _: True,
            adapter=SimpleNamespace(validate_plan=lambda _: None),
        ),
    )
    step = {
        "id": "create-once",
        "op": "upload",
        "after": "created",
        "target": {"selector": "input[type=file]"},
        "allow_preexisting": False,
        "upload": {"files": [{"path": "/fixture/video.mp4", "size": 12, "sha256": "a" * 64}]},
        "effects": {"real_backend_write": True, "creates_object": True},
    }
    plan = {
        "project_id": "neutral",
        "environment": "https://example.test",
        "start_url": "https://example.test/import",
        "inputs": {},
        "steps": [step],
        "poll_ms": 200,
    }
    validate(plan)
    assert upload_count(plan) == 1
    assert sum(s["after"] == "created" for s in plan["steps"]) == 1
    for invalid in [
        dict(step, effects={}),
        dict(step, effects={"creates_object": True, "real_backend_write": False}),
        dict(step, id="another"),
        dict(step, op="hover"),
    ]:
        with pytest.raises(ValueError, match="One creation maximum"):
            validate({**plan, "steps": [invalid]})
    duplicate = copy.deepcopy(step)
    duplicate["id"] = "second"
    with pytest.raises(ValueError, match="One creation maximum"):
        validate({**plan, "steps": [step, duplicate]})
    # MOS等既有click创建仍沿用原预算，不需要新增上传声明。
    validate({**plan, "steps": [{"id": "create-once", "op": "click", "after": "created"}]})
