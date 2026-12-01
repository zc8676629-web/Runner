"""向浏览器进程异步申请问题截图。

先保留文字问题，截图使用独立期限和现场校验；缺图不会拖住执行或恢复。"""

import hashlib
import json
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from .engine import atomic_json
from .rpc_transport import RpcTransportError, encode_session_payload, read_rpc_json, worker_error


def request_screenshot(
    adapter, run_dir, problem, expected_url, *, timeout_ms=None, temporary=False
):
    """异步提交带方案身份的限时截图请求，失败只记录缺图，不阻塞主流程。"""
    if timeout_ms is not None and (type(timeout_ms) is not int or not 1 <= timeout_ms <= 30000):
        raise ValueError("INVALID_SCREENSHOT_TIMEOUT")
    # Unix时间只用于跨进程扣传输；严格等待仍使用下方现有单调时钟。
    capture_deadline_ms = int(time.time() * 1000) + timeout_ms if timeout_ms is not None else None
    out = Path(run_dir).resolve() / "bugs"
    out.mkdir(parents=True, exist_ok=True)
    stem = datetime.now().astimezone().strftime("%H%M%S") + "-" + uuid4().hex[:8]
    if temporary:
        stem = "wb-" + stem
    file = out / (stem + ".jpg")
    # An existing worker can have a narrower output root than a new batch.
    # Reuse that authorized spool without restarting or reconnecting Chrome.
    try:
        connection = json.loads(adapter.state_file.read_text())
        spool = connection.get("evidence_root")
        if spool:
            cache = (
                Path(spool)
                / "runner-evidence"
                / hashlib.sha256(str(Path(run_dir).resolve()).encode()).hexdigest()[:16]
            )
            cache.mkdir(parents=True, exist_ok=True)
            file = cache / (stem + ".jpg")
    except (OSError, ValueError):
        pass  # optional image errors are recorded by the bounded submitter
    report = out / (stem + "-problem.json")
    record = {
        "project_id": adapter.plan.get("project_id", "example"),
        "problem": problem,
        "expected_url": expected_url,
        "image": str(file),
        "status": "request_pending",
        "requested_at": datetime.now().astimezone().isoformat(),
    }
    atomic_json(report, record)

    def submit():
        try:
            connection = json.loads(adapter.state_file.read_text())
            req = urllib.request.Request(
                "http://127.0.0.1:" + str(connection["port"]) + "/",
                data=encode_session_payload(
                    adapter,
                    {
                        "op": "screenshot_async",
                        "args": {
                            "match": expected_url,
                            "expectedUrl": expected_url,
                            "file": str(file.resolve()),
                            **(
                                {
                                    "captureTimeoutMs": timeout_ms,
                                    "captureDeadlineMs": capture_deadline_ms,
                                }
                                if timeout_ms is not None
                                else {}
                            ),
                            "event": {
                                "project_id": adapter.plan.get("project_id", "example"),
                                **problem,
                            },
                        },
                    },
                ),
                headers={
                    adapter.header: connection["token"],
                    "Content-Type": "application/json",
                },
            )
            # Only an enqueue acknowledgement, never the image. A short-lived
            # non-daemon thread survives an immediate blocked-run exit, bounded
            # to 150ms; ordinary execution continues without joining it.
            ack = read_rpc_json(req, timeout=0.15, operation="screenshot_async")
            if ack.get("error"):
                raise worker_error(
                    "SCREENSHOT_WORKER_ERROR", ack, req, operation="screenshot_async"
                )
            record.update(status="queued" if ack.get("accepted") else "missing", ack=ack)
        except Exception as error:  # noqa: BLE001 - optional evidence must not block execution
            record.update(status="missing", error_type=type(error).__name__)
            if isinstance(error, RpcTransportError):
                record["transport_error"] = error.diagnostic
        atomic_json(report, record)

    thread = threading.Thread(target=submit, name="runner-evidence-enqueue", daemon=False)
    thread.start()
    return {
        "problem_record": str(report),
        "image": str(file),
        "status": "request_pending",
    }


WORKBENCH_SCREENSHOTS = {"version": 1, "snapshots": "step", "screenshots": "workbench"}


def validate_evidence_policy(policy):
    """显式逐步策略只接受已实现字段；缺省不改变历史计划行为。"""
    if policy is None:
        return None
    if (
        not isinstance(policy, dict)
        or set(policy) - {"version", "snapshots", "screenshots", "image_timeout_ms"}
        or type(policy.get("version")) is not int
        or policy.get("version") != 1
        or policy.get("snapshots") != "step"
        or not isinstance(policy.get("screenshots", "off"), str)
        or policy.get("screenshots", "off")
        not in {"off", "before_after", "before_after_required", "workbench"}
        or type(policy.get("image_timeout_ms", 3000)) is not int
        or not 1 <= policy.get("image_timeout_ms", 3000) <= 30000
    ):
        raise ValueError("INVALID_STEP_EVIDENCE_POLICY")
    result = {"version": 1, "snapshots": "step", "screenshots": policy.get("screenshots", "off")}
    if result["screenshots"] == "before_after_required" or "image_timeout_ms" in policy:
        result["image_timeout_ms"] = policy.get("image_timeout_ms", 3000)
    return result


def _evidence_value(value):
    """证据保留业务值，但不落盘已知凭据字段；观察票据本身不是账户令牌。"""
    secrets = {
        "password",
        "cookie",
        "authorization",
        "api_key",
        "access_token",
        "session_token",
        "secret",
    }
    if isinstance(value, dict):
        return {
            key: "[REDACTED]" if str(key).lower() in secrets else _evidence_value(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_evidence_value(item) for item in value]
    return value


class RequiredStepEvidenceError(RuntimeError):
    """严格截图门禁失败；调用方区分未派发与业务已核验，不能重放副作用。"""

    def __init__(self, step_id, phase, reason, *, business_verified=False):
        self.step_id = step_id
        self.phase = phase
        self.reason = reason
        self.business_verified = business_verified
        self.dispatched = False if phase == "before" else None
        super().__init__(f"STEP_EVIDENCE_REQUIRED_MISSING: {step_id}:{phase}:{reason}")


class StepEvidence:
    """保存逐步JSON与公共截图引用；可选严格门禁只等待已有队列元数据，不控制浏览器。"""

    def __init__(self, plan, adapter, run_dir):
        """从固定计划读取策略；文件名使用步骤ID摘要，拒绝路径穿越。"""
        self.policy = validate_evidence_policy(plan.get("evidence_policy"))
        self.plan, self.adapter, self.root = plan, adapter, Path(run_dir) / "evidence"
        self.latest = {}
        self.entries = {}
        self.status = "ready"
        if self.policy:
            summary = self.root / "summary.json"
            try:
                if summary.exists():
                    self.entries = json.loads(summary.read_text()).get("steps", {})
            except (OSError, ValueError):
                if self.policy["screenshots"] != "workbench":
                    raise

    def observe(self, step, snapshot, state):
        """在内存保留最新观察；每步第一次观察持久化，正常轮询不重复写盘。"""
        if not self.policy:
            return
        from copy import deepcopy

        self.latest[step["id"]] = deepcopy(snapshot)
        if "before" not in self.entries.get(step["id"], {}):
            self.capture(step, "before", snapshot, state, boundary="first_observation")

    def capture(self, step, phase, snapshot, state, *, boundary, _recovery=False):
        """落盘当时观察及派发状态；截图请求只代表请求时点，不保证像素与JSON同刻。"""
        if not self.policy:
            return
        try:
            self._capture(step, phase, snapshot, state, boundary=boundary, _recovery=_recovery)
        except OSError:
            if self.policy["screenshots"] != "workbench":
                raise

    def _capture(self, step, phase, snapshot, state, *, boundary, _recovery):
        step_id = step["id"]
        step_dir = self.root / "steps" / hashlib.sha256(step_id.encode()).hexdigest()[:20]
        entry = self.entries.setdefault(step_id, {})
        previous = entry.get(phase, {})
        if (
            self.policy["screenshots"] == "before_after_required"
            and phase == "after"
            and previous
            and not _recovery
        ):
            raise RequiredStepEvidenceError(
                step_id, phase, "after_evidence_requires_recovery", business_verified=True
            )
        # 每次派发尝试单独保留before，重观察不会覆盖先前已派发的现场。
        attempt = state.get("actions", {}).get(step_id, {}).get("armed_at_ms")
        suffix = hashlib.sha256(str(attempt).encode()).hexdigest()[:12] if attempt else "initial"
        if _recovery:
            suffix += "-recovery-" + uuid4().hex[:12]
        file = step_dir / f"{phase}-{suffix}.json"
        record = {
            "schema": 1,
            "project_id": self.plan.get("project_id", "example"),
            "step_id": step_id,
            "phase": phase,
            "boundary": boundary,
            "recorded_at": datetime.now().astimezone().isoformat(),
            "operation": step.get("op"),
            "target": step.get("target"),
            **({"drag_target": step.get("drag_target")} if step.get("op") == "drag" else {}),
            "expectation": {
                "after": step.get("after"),
                "checks": step.get("expect"),
                "assertions": step.get("assertions"),
            },
            "run_status": state.get("status"),
            "failure": {"reason": state.get("reason"), "details": state.get("failure_details")},
            "action_ref": step.get("action_ref"),
            "inputs": {**self.plan.get("inputs", {}), **step.get("input_overrides", {})},
            "identity": state.get("identity"),
            "bindings": state.get("bindings", {}),
            "dispatch": state.get("actions", {}).get(step_id, {}),
            "observation": snapshot,
        }
        atomic_json(file, _evidence_value(record))
        phase_record = {"snapshot": str(file), "boundary": boundary, "status": "snapshot_saved"}
        if previous.get("snapshot") and previous["snapshot"] != str(file):
            entry.setdefault("previous_captures", []).append(previous)
            previous = {}
        mode = self.policy["screenshots"]
        legacy_capture = self.policy["screenshots"] in {
            "before_after",
            "before_after_required",
        } and (
            boundary != "first_observation"
            or step.get("op") == "wait"
            or step.get("allow_preexisting")
        )
        workbench_capture = mode == "workbench" and (
            phase != "before"
            or (
                boundary != "first_observation"
                and (
                    step.get("op") in {"upload", "drag"}
                    or step.get("page_handoff")
                    or step.get("after") == "created"
                )
            )
        )
        if snapshot.get("screenshot_sensitive") is True:
            phase_record["screenshot_withheld"] = "private_view"
        elif (legacy_capture or workbench_capture) and not previous.get("screenshot"):
            try:
                phase_record["screenshot"] = request_screenshot(
                    self.adapter,
                    step_dir,
                    {
                        "step_id": step_id,
                        "phase": phase,
                        "boundary": boundary,
                        "snapshot": str(file),
                        "capture_guarantee": "required_boundary_capture"
                        if self.policy["screenshots"] == "before_after_required"
                        else "asynchronous_request_only",
                    },
                    snapshot.get("url", self.plan.get("start_url")),
                    **(
                        {"timeout_ms": self.policy["image_timeout_ms"]}
                        if "image_timeout_ms" in self.policy
                        else {"timeout_ms": 2500}
                        if workbench_capture
                        else {}
                    ),
                    **({"temporary": True} if workbench_capture else {}),
                )
            except Exception as error:  # noqa: BLE001 - 缺图不得改变动作派发与恢复
                phase_record["screenshot"] = {
                    "status": "missing",
                    "error_type": type(error).__name__,
                }
        elif previous.get("screenshot"):
            phase_record["screenshot"] = previous["screenshot"]
        phase_record["expected_url"] = snapshot.get("url", self.plan.get("start_url"))
        entry[phase] = phase_record
        self.refresh_summary()
        if (
            self.policy["screenshots"] == "before_after_required"
            and phase in {"before", "after"}
            and phase_record.get("screenshot")
        ):
            self._wait_required_image(step_id, phase, state)

    def recover_after(self, step, snapshot, state):
        """只读补采当前已核验现场，使用新文件；保留原时点缺图，不重放业务动作。"""
        if not self.policy or self.policy["screenshots"] != "before_after_required":
            raise ValueError("REQUIRED_EVIDENCE_RECOVERY_POLICY_REQUIRED")
        record = state.get("actions", {}).get(step["id"], {})
        expected_url = record.get("verification", {}).get("url")
        expected_binding = record.get("verification", {}).get("page_binding")
        binding_matches = True
        if expected_binding:
            from .page_handoff import same_managed_target

            binding_matches = same_managed_target(expected_binding, snapshot.get("page_binding"))
        if (
            record.get("status") not in {"verified", "skipped"}
            or not expected_url
            or not snapshot.get("identity_ok")
            or not snapshot.get("after")
            or snapshot.get("url") != expected_url
            or not binding_matches
        ):
            raise RequiredStepEvidenceError(
                step["id"],
                "after",
                "evidence_recovery_context_mismatch",
                business_verified=record.get("status") == "verified",
            )
        self.capture(
            step,
            "after",
            snapshot,
            state,
            boundary="evidence_recovery",
            _recovery=True,
        )
        return self.entries[step["id"]]["after"]

    def _wait_required_image(self, step_id, phase, state):
        """在明确边界等待当前请求，不重入队；期限或终态失败立即保留证据并报门禁。"""
        deadline = time.monotonic() + self.policy["image_timeout_ms"] / 1000
        item = self.entries[step_id][phase]
        while True:
            self.refresh_summary()
            if item.get("image_status") == "captured":
                item["required_image_status"] = "satisfied"
                self.refresh_summary()
                return
            if item.get("image_status") != "pending":
                detail = item.get("image_detail", {})
                reason = detail.get("reason") or detail.get("status") or "image_missing"
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                reason = "required_image_timeout"
                break
            time.sleep(min(0.025, remaining))
        item["required_image_status"] = "failed"
        item["required_image_reason"] = reason
        self.refresh_summary()
        raise RequiredStepEvidenceError(
            step_id,
            phase,
            reason,
            business_verified=state.get("actions", {}).get(step_id, {}).get("status") == "verified",
        )

    def finish(self, state):
        """结束或阻塞时保存最后现场；没有观察也明确记录，不虚构页面状态。"""
        if not self.policy:
            return
        self.status = state.get("status", "unknown")
        if self.status == "blocked":
            index = state.get("index", 0)
            if index < len(self.plan.get("steps", [])):
                step = self.plan["steps"][index]
                self.capture(
                    step,
                    "blocked",
                    self.latest.get(step["id"], {}),
                    state,
                    boundary="execution_blocked",
                )
        try:
            self.refresh_summary()
        except OSError:
            if self.policy["screenshots"] != "workbench":
                raise

    def refresh_summary(self):
        """只读已有截图回执/元数据汇总，不轮询、不等待、不把queued当已捕获。"""
        if not self.policy:
            return
        counts = {"captured": 0, "pending": 0, "missing": 0, "not_requested": 0}
        for phases in self.entries.values():
            for phase in ("before", "after", "blocked"):
                if phase not in phases:
                    continue
                item = phases[phase]
                screenshot = item.get("screenshot")
                if not screenshot:
                    item["image_status"] = "not_requested"
                else:
                    report = {}
                    try:
                        report_path = screenshot.get("problem_record")
                        if report_path:
                            report = json.loads(Path(report_path).read_text())
                        metadata_path = report.get("ack", {}).get("metadata")
                        metadata = (
                            json.loads(Path(metadata_path).read_text())
                            if metadata_path and Path(metadata_path).is_file()
                            else {}
                        )
                        status = (
                            metadata.get("status")
                            or report.get("status")
                            or screenshot.get("status")
                        )
                        if (
                            status == "captured"
                            and Path(screenshot.get("image", "")).is_file()
                            and Path(screenshot["image"]).stat().st_size > 0
                        ):
                            strict = self.policy["screenshots"] == "before_after_required"
                            captured_url = metadata.get("captured_url") or metadata.get(
                                "capturedUrl"
                            )
                            if strict and captured_url != item.get("expected_url"):
                                item["image_status"] = "missing"
                                metadata = {
                                    **metadata,
                                    "reason": "captured_url_mismatch_or_missing",
                                }
                            else:
                                item["image_status"] = "captured"
                        elif status in {"request_pending", "queued", "pending"}:
                            item["image_status"] = "pending"
                        else:
                            item["image_status"] = "missing"
                        item["image_detail"] = metadata or report or screenshot
                    except (OSError, ValueError, TypeError):
                        item["image_status"] = "pending"
                        item["image_detail"] = {"reason": "metadata_unavailable"}
                if item.get("required_image_status") == "failed":
                    # 超时后的迟到图片不能追溯改变当时门禁失败的结论。
                    item["image_status"] = "missing"
                counts[item["image_status"]] += 1
        atomic_json(
            self.root / "summary.json",
            {
                "schema": 1,
                "policy": self.policy,
                "run_status": self.status,
                "updated_at": datetime.now().astimezone().isoformat(),
                "image_counts": counts,
                "steps": self.entries,
                "note": "JSON为当时观察；普通截图异步，严格模式门禁失败不改写业务结果。pending不代表已捕获。",
            },
        )
