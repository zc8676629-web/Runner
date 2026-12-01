"""把已完成执行的固定文稿和图片交给审核队列，不占浏览器槽位。

自动准备只消费同对象已核验的导出正文；审核模型由宿主Agent派发，不启动付费客户端。
"""

import argparse
import copy
import fcntl
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

from .engine import Blocked, atomic_json, digest
from .review_queue import ReviewQueue


def _identity(value):
    result = copy.deepcopy(value)
    result["id"] = result.get("id") or result.get("object_id") or result.get("scheme_id")
    return result


def publish_review(queue, task_id, manifest):
    """核对真实完成任务、对象和审核范围，再幂等发布完整产物。"""
    with queue.locked() as state:
        task = copy.deepcopy(state["tasks"][task_id])
        config = copy.deepcopy(state.get("reviews"))
    if not config or task["status"] != "completed" or not task.get("result", {}).get("identity"):
        raise Blocked("REVIEW_SOURCE_TASK_NOT_COMPLETED")
    expected = _identity(task["result"]["identity"])
    actual = _identity(manifest.get("identity", {}))
    if (
        manifest.get("source_task_id") != task_id
        or manifest.get("project_id") != queue.project_id
        or not expected.get("id")
        or any(
            actual.get(k) != expected.get(k)
            for k in ("id", "url", "platform", "mode", "name", "brand", "product", "category")
            if expected.get(k) is not None
        )
        or manifest.get("required_checks", config["required_checks"]) != config["required_checks"]
    ):
        raise Blocked("REVIEW_SOURCE_IDENTITY_OR_SCOPE_MISMATCH")
    manifest = {**copy.deepcopy(manifest), "identity": actual}
    manifest.setdefault("required_checks", list(config["required_checks"]))
    manifest["context"] = {
        **config.get("context", {}),
        "inputs": task.get("spec", {}).get("inputs", {}),
    }
    # 审核依据也固定到同一输入包，不能在审核期间静默换成另一版采纳清单。
    for reference in config.get("context", {}).get("reference_documents", []):
        path = Path(reference["path"])
        if (
            not path.is_absolute()
            or hashlib.sha256(path.read_bytes()).hexdigest() != reference["sha256"]
        ):
            raise Blocked("REVIEW_REFERENCE_CHANGED")
        artifact = {"path": str(path), "sha256": reference["sha256"], "kind": "review_reference"}
        same = [row for row in manifest["artifacts"] if row["path"] == str(path)]
        if same and same != [artifact]:
            raise Blocked("REVIEW_REFERENCE_CONFLICT")
        if not same:
            manifest["artifacts"].append(artifact)
    manifest["source_completion"] = {
        "status": "completed",
        "queue_root": str(queue.root),
        "result_hash": digest(task["result"]),
        "source_task_id": task_id,
    }
    job = ReviewQueue(config["root"], project_id=queue.project_id).enqueue(manifest)
    with queue.locked() as state:
        if (
            digest(state["tasks"][task_id]["result"])
            != manifest["source_completion"]["result_hash"]
        ):
            raise Blocked("REVIEW_SOURCE_RESULT_CHANGED")
        state.setdefault("review_outbox", {})[task_id] = {
            "status": "enqueued",
            "job_id": job["job_id"],
            "root": config["root"],
            "source_result_hash": manifest["source_completion"]["result_hash"],
        }
    return job


def start_preparation(queue, task_id):
    """启动独立本地采集进程；失败只记审核缺口，不回退已成功的业务任务。"""
    out = queue.root / "runs" / task_id
    out.mkdir(parents=True, exist_ok=True)
    try:
        env = os.environ.copy()
        env.pop("RUNNER_TASK_BINDING_FILE", None)
        runtime = str(Path(__file__).resolve().parents[1])
        env["PYTHONPATH"] = runtime + os.pathsep + env.get("PYTHONPATH", "")
        with (out / "review-preparation.log").open("a") as log:
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "runner_core.review_dispatch",
                    "--queue",
                    str(queue.root),
                    "--project",
                    queue.project_id,
                    "--task-id",
                    task_id,
                ],
                stdout=log,
                stderr=subprocess.STDOUT,
                env=env,
            )
        atomic_json(
            out / "review-preparation-process.json", {"pid": process.pid, "task_id": task_id}
        )
    except OSError as error:
        atomic_json(out / "review-preparation-error.json", {"error_type": type(error).__name__})


def prepare_review(queue, task_id):
    """从已核验导出制作清单，准备结束即入审核，不等待其他标签或方案。"""
    out = queue.root / "runs" / task_id
    out.mkdir(parents=True, exist_ok=True)
    with (out / "review-preparation.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "preparing"}
        with queue.locked() as state:
            task = copy.deepcopy(state["tasks"][task_id])
            config = copy.deepcopy(state.get("reviews"))
            prior = copy.deepcopy(state.get("review_outbox", {}).get(task_id, {}))
        if prior.get("status") == "enqueued":
            return prior
        if not config or task["status"] != "completed":
            raise Blocked("REVIEW_SOURCE_TASK_NOT_COMPLETED")
        result = task["result"]
        identity = _identity(result.get("identity", {}))
        directory = out / "review-artifacts"
        directory.mkdir(exist_ok=True)
        # 产品可以输出任意固定产物；公共层不猜其导出格式、页面字段或CDN。
        prepared = None
        if isinstance(result.get("review_artifacts"), list) and result["review_artifacts"]:
            prepared = {
                "artifacts": result["review_artifacts"],
                "review_contract": result.get("review_contract"),
            }
        else:
            from .projects import load_project

            hook = getattr(load_project(queue.project_id).adapter, "prepare_review_artifacts", None)
            if hook:
                prepared = hook(task, directory, config)
        if not prepared:
            with queue.locked() as state:
                state.setdefault("review_outbox", {})[task_id] = {
                    "status": "awaiting_artifacts",
                    "reason": "NO_VERIFIED_BOUND_EXPORT",
                    "source_result_hash": digest(result),
                }
            return {"status": "awaiting_artifacts"}
        artifacts = prepared["artifacts"]
        manifest = {
            "schema": 1,
            "project_id": queue.project_id,
            "source_task_id": task_id,
            "identity": identity,
            "required_checks": config["required_checks"],
            "version": task.get("spec", {}).get("action_version", "artifact-sha256"),
            "source_completion": {"status": "completed"},
            "artifacts": artifacts,
            **(
                {"review_contract": prepared["review_contract"]}
                if prepared.get("review_contract")
                else {}
            ),
            "context": {
                **config.get("context", {}),
                "inputs": task.get("spec", {}).get("inputs", {}),
            },
        }
        atomic_json(out / "review-manifest.json", manifest)
        job = publish_review(queue, task_id, manifest)
        return {"status": "enqueued", "job_id": job["job_id"]}


def main():
    """独立采集入口；只有本地审核准备发生异常，业务完成状态保持原样。"""
    from .task_queue import TaskQueue

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queue", required=True)
    parser.add_argument("--project", default="example")
    parser.add_argument("--task-id", required=True)
    args = parser.parse_args()
    queue = TaskQueue(args.queue, project_id=args.project)
    try:
        print(json.dumps(prepare_review(queue, args.task_id), ensure_ascii=False))
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        with queue.locked() as state:
            state.setdefault("review_outbox", {})[args.task_id] = {
                "status": "attention",
                "reason": type(error).__name__,
            }
        print(json.dumps({"status": "attention", "reason": type(error).__name__}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
