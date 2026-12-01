"""回读实际工作台上的批次、派发面板和任务全流程，供交付前核对。"""

import hashlib
import json
import os
from urllib.parse import quote, urlencode
from urllib.request import ProxyHandler, build_opener

from .store import WorkspaceError


def verify_delivery(project, *, port=8766, paths=(), queue_ids=()):
    """只读检查当前项目，可限定具体批次。保留真正未完成的步骤和技术原因。"""
    project_id = quote(project, safe="")
    base = f"http://127.0.0.1:{port}"
    client = build_opener(ProxyHandler({}))

    def read(path, **params):
        query = "?" + urlencode(params) if params else ""
        with client.open(base + path + query, timeout=10) as response:
            return json.load(response)

    overview = read("/api/overview", workspace=project)
    indices = {queue["id"]: queue for queue in overview["queues"]}
    wanted = {hashlib.sha256(os.fsencode(path.resolve())).hexdigest()[:24] for path in paths}
    wanted.update(queue_ids)
    missing = wanted - indices.keys()
    queues = [queue for key, queue in indices.items() if not wanted or key in wanted]
    if not queues and not missing:
        raise WorkspaceError("该项目尚无已关联的 Runner 批次")
    workspaces = {
        tuple(ref): tuple(chain["current"])
        for chain in overview.get("workflows", [])
        for ref in chain["segments"]
    }
    issues = [
        {"queue": key, "area": "批次", "reason": "WORKBENCH_QUEUE_NOT_FOUND"}
        for key in sorted(missing)
    ]
    checked_details = set()
    for queue in queues:
        queue_id = queue["id"]
        if queue["status"].startswith("QUEUE_"):
            issues.append({"queue": queue_id, "area": "批次", "reason": queue["status"]})
        dispatch = read(f"/api/projects/{project_id}/queues/{queue_id}/dispatch")
        for route in dispatch["routes"]:
            if route["status"] not in {"completed", "archived"}:
                issues.append({
                    "queue": queue_id, "task": route["id"], "area": "派发",
                    "status": route["status"], "reason": route.get("reason"),
                })
        for task in queue["tasks"]:
            if task["status"] == "archived":
                continue
            ref = (queue_id, task["id"])
            checked = workspaces.get(ref, ref)
            if checked in checked_details:
                continue
            checked_details.add(checked)
            detail = read(
                "/api/task", queue=ref[0], task=ref[1], workspace=project, workflow="true",
            )
            if detail.get("attention"):
                issues.append({
                    "queue": queue_id, "task": task["id"], "area": "任务详情",
                    "reason": detail["attention"],
                })
            for segment in detail.get("segments") or [detail]:
                if not segment["flow"]["steps"] and segment["status"] != "archived":
                    issues.append({
                        "queue": queue_id, "task": task["id"], "area": "任务详情",
                        "reason": "WORKBENCH_STEP_RECORD_MISSING",
                    })
                for step in segment["flow"]["steps"]:
                    if step["status"] in {"blocked", "pending", "running", "unverified"}:
                        issues.append({
                            "queue": queue_id, "task": task["id"], "area": "任务详情",
                            "step": step.get("id") or step["title"], "status": step["status"],
                            "reason": segment.get("reason"),
                        })
    return {"status": "NEEDS_ATTENTION" if issues else "VERIFIED",
            "queues": len(queues), "details": len(checked_details), "issues": issues}
