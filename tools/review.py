"""审核队列本地命令：发布固定产物、领取、续约和保存结果，不调用浏览器或模型。"""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "execution-runtime"))


def completed_result(job):
    """汇总只接纳与完成回执hash一致的结果，不能把被改写的文件当审核事实。"""
    from runner_core.engine import Blocked, digest

    if job.get("status") != "completed":
        return None
    result = json.loads(Path(job["result_path"]).read_text())
    if digest(result) != job.get("result_hash"):
        raise Blocked("REVIEW_COMPLETED_RESULT_CHANGED")
    return result


def main(argv=None):
    """宿主按空闲审核名额领取全稿，结果完成后原子保存，Bug清单另由主Agent复核。"""
    from runner_core.engine import atomic_json
    from runner_core.review_dispatch import prepare_review, publish_review
    from runner_core.review_queue import ReviewQueue
    from runner_core.task_queue import TaskQueue

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "operation",
        choices=[
            "configure",
            "prepare",
            "publish",
            "enqueue",
            "claim",
            "heartbeat",
            "resume",
            "cancel",
            "finish",
            "status",
            "collect",
        ],
    )
    parser.add_argument("--queue", type=Path, help="浏览器执行队列")
    parser.add_argument(
        "--review-root", type=Path, help="独立审核队列；与queue二选一或configure时指定"
    )
    parser.add_argument("--project", default="example")
    parser.add_argument("--required-check", action="append")
    parser.add_argument(
        "--stale-after-s", type=int, help="configure固定审核心跳期限，30..3600秒；新队列默认600秒"
    )
    parser.add_argument("--evidence")
    parser.add_argument(
        "--context", type=Path, help="固定审核范围、采纳Bug基线及去重清单引用的JSON"
    )
    parser.add_argument("--task-id")
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--owner")
    parser.add_argument("--job-id")
    parser.add_argument("--lease-id")
    parser.add_argument("--result", type=Path)
    parser.add_argument("--output", type=Path, help="把完整审核包写本地文件，终端仅打印摘要")
    args = parser.parse_args(argv)
    if not args.queue and not args.review_root:
        parser.error("需要queue或review-root")
    if args.stale_after_s is not None and args.operation != "configure":
        parser.error("stale-after-s仅允许configure，其他入口读取已固定期限")
    queue = TaskQueue(args.queue, project_id=args.project) if args.queue else None
    if args.operation == "configure":
        if not queue or not args.evidence:
            parser.error("configure需要queue/evidence")
        queue.configure_reviews(
            review_root=args.review_root,
            stale_after_s=args.stale_after_s,
            required_checks=args.required_check,
            evidence=args.evidence,
            context=json.loads(args.context.read_text()) if args.context else None,
        )
        result = {"status": "REVIEW_CONFIGURED", "maximum": 3}
    elif args.operation in {"prepare", "publish"}:
        if not queue or not args.task_id:
            parser.error("prepare/publish需要queue/task-id")
        if args.operation == "prepare":
            result = prepare_review(queue, args.task_id)
        else:
            if not args.manifest:
                parser.error("publish需要manifest")
            result = publish_review(queue, args.task_id, json.loads(args.manifest.read_text()))
    else:
        review_root = args.review_root
        if review_root is None:
            with queue.locked() as state:
                review_root = state.get("reviews", {}).get("root")
            if not review_root:
                parser.error("本批尚未配置审核队列")
        reviews = ReviewQueue(review_root, project_id=args.project)
        if args.operation == "enqueue":
            if not args.manifest:
                parser.error("enqueue需要manifest；关联执行任务建议使用publish")
            result = reviews.enqueue(json.loads(args.manifest.read_text()))
        elif args.operation == "claim":
            if not args.owner:
                parser.error("claim需要owner")
            result = reviews.claim(args.owner) or {"status": "NO_AVAILABLE_REVIEW"}
        elif args.operation in {"heartbeat", "resume", "cancel", "finish"}:
            if not args.job_id or not args.lease_id:
                parser.error("需要job-id和lease-id")
            if args.operation == "finish":
                if not args.result:
                    parser.error("finish需要result")
                result = reviews.finish(
                    args.job_id, args.lease_id, json.loads(args.result.read_text())
                )
            elif args.operation in {"resume", "cancel"}:
                if not args.evidence:
                    parser.error("resume/cancel需要evidence")
                result = getattr(reviews, args.operation)(
                    args.job_id, args.lease_id, evidence=args.evidence
                )
            else:
                result = reviews.heartbeat(args.job_id, args.lease_id)
        else:
            result = reviews.snapshot()
            if args.operation == "collect":
                # 仅汇总独立候选和覆盖，语义去重及正式Bug编号仍由主Agent处理。
                result = {
                    "project_id": args.project,
                    "reviews": [
                        {
                            "job_id": job["job_id"],
                            "status": job["status"],
                            "outcome": job.get("outcome"),
                            "identity": job["manifest"]["identity"],
                            "result": completed_result(job),
                        }
                        for job in result["jobs"].values()
                    ],
                }
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(args.output, result)
        result = {
            "status": result.get("status", "SAVED"),
            "job_id": result.get("job_id"),
            "lease_id": result.get("lease_id"),
            "output": str(args.output.resolve()),
        }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
