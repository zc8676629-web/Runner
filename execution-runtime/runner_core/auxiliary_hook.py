"""在文稿生成完成后按计划启动可选的异步初筛。

只收集辅助线索，不改执行路线，不把初筛结果当作正式用例结论。"""

import hashlib
import json
from pathlib import Path

from .engine import atomic_json


def _start_review(plan, state, run_dir):
    policy = plan.get("auxiliary_review")
    if not policy:
        return None
    out = Path(run_dir)
    identity = state.get("identity")
    exports = [
        record.get("facts", {}).get("export", {})
        for record in state.get("actions", {}).values()
        if record.get("status") == "verified"
    ]
    current = next(
        (
            item
            for item in reversed(exports)
            if identity
            and item.get("url") == identity["url"]
            and isinstance(item.get("text"), str)
            and item["text"].strip()
        ),
        None,
    )
    receipt_path = out / "auxiliary-receipt.json"
    if not current:
        receipt = {"status": "unreviewed", "reason": "NO_BOUND_ACTUAL_MANUSCRIPT", "model_calls": 0}
    else:
        from .auxiliary_jobs import AuxiliaryJobs

        digest = hashlib.sha256(current["text"].encode("utf-8")).hexdigest()
        context = {"fixed_inputs": plan.get("inputs", {}), "review_kind": policy["kind"]}
        key = {
            "identity": identity,
            "artifact_sha256": digest,
            "runtime_version": plan.get("action_pin", {}).get("version", "unknown"),
            "policy": policy,
            "review_contract": 1,
            "context": context,
        }
        key_hash = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()
        job_id = "review-" + key_hash[:32]
        receipts = out / "auxiliary-receipts"
        receipts.mkdir(exist_ok=True)
        version_receipt = receipts / (job_id + ".json")
        if version_receipt.exists():
            receipt = json.loads(version_receipt.read_text())
            if receipt.get("review_key") != key:
                raise ValueError("AUXILIARY_RECEIPT_IDENTITY_MISMATCH")
            atomic_json(receipt_path, receipt)
            return receipt
        # Content-addressed artifacts preserve prior reviews across recovery.
        artifact = out / "artifacts" / ("manuscript-" + digest[:20] + ".md")
        artifact.parent.mkdir(exist_ok=True)
        if not artifact.exists():
            artifact.write_text(current["text"], encoding="utf-8")
        if hashlib.sha256(artifact.read_bytes()).hexdigest() != digest:
            raise ValueError("AUXILIARY_ARTIFACT_HASH_MISMATCH")
        jobs_root = out.parent.parent / "auxiliary"
        try:
            receipt = AuxiliaryJobs(jobs_root).submit(
                job_id,
                identity=identity,
                artifact_path=artifact,
                artifact_sha256=digest,
                runtime_version=plan.get("action_pin", {}).get("version", "unknown"),
                timeout_s=policy.get("timeout_s", 45),
                context=context,
            )
            receipt.update(
                root=str(jobs_root),
                job_id=job_id,
                artifact_path=str(artifact),
                artifact_sha256=digest,
            )
        except (OSError, ValueError, RuntimeError) as error:
            receipt = {
                "status": "unreviewed",
                "reason": "AUXILIARY_START_FAILED",
                "error_type": type(error).__name__,
                "model_calls": 0,
            }
    if current:
        receipt["review_key"] = key
        atomic_json(version_receipt, receipt)
    atomic_json(receipt_path, receipt)
    return receipt


def start_review(plan, state, run_dir):
    # Optional post-processing cannot change completed business state or ledger cleanup.
    """在符合计划约定的阶段启动辅助审核，并把任务记录关联到执行状态。"""
    try:
        return _start_review(plan, state, run_dir)
    except Exception as error:
        receipt = {
            "status": "unreviewed",
            "reason": "AUXILIARY_START_FAILED",
            "error_type": type(error).__name__,
            "model_calls": 0,
        }
        try:
            atomic_json(Path(run_dir) / "auxiliary-start-failure.json", receipt)
        except OSError:
            pass
        return receipt
