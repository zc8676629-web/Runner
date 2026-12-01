"""连续执行计划中的原子步骤，并保存可恢复的状态机。

适配器提供当前观察和受保护动作；Engine 负责顺序、超时、对象绑定和有界恢复。
普通等待不调用模型，提交未知时先查结果，真正阻塞后保存首次现场。"""

import hashlib
import json
import os
import time
import traceback
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

from .contracts import NeutralHooks


class Blocked(RuntimeError):
    """需要停止本次执行并保留现场的异常；由 run 入口写出最终状态。"""

    pass


def atomic_json(path, value):
    """先写临时文件并刷盘，再原子替换目标，避免监控或恢复读到半份 JSON。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def digest(value):
    """对结构化数据生成稳定摘要，用于固定计划、输入和证据身份。"""
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


class Engine:
    """执行单条固定计划的状态机；adapter 操作页面，judge 仅处理受限候选判断。"""

    def __init__(
        self,
        plan,
        adapter,
        judge,
        state_path,
        *,
        clock=time.monotonic,
        sleep=time.sleep,
        stop_requested=lambda: False,
        emit=lambda *a, **kw: None,
        hooks=None,
        block_judge=None,
    ):
        """加载既有断点或建立初始状态，并拒绝用不同计划、不同产品恢复旧任务。"""
        from .execution_policy import validate_execution_policy

        # 直接使用公共Engine的采集调用同样受显式禁令约束，不能只依赖CLI预检。
        validate_execution_policy(plan)
        self.hooks = hooks or NeutralHooks()
        self.current_step = {}
        self.last_step_observation = None
        self.block_judge = block_judge
        self.plan, self.adapter, self.judge = plan, adapter, judge
        self.path, self.clock, self.sleep = Path(state_path), clock, sleep
        self.stop_requested, self.emit = stop_requested, emit
        self.poll = plan.get("poll_ms", 200) / 1000
        self.state = (
            json.loads(self.path.read_text())
            if self.path.exists()
            else {
                "plan_hash": digest(plan),
                "project_id": plan.get("project_id", "example"),
                "index": 0,
                "status": "ready",
                "actions": {},
                "identity": None,
            }
        )
        if self.state["plan_hash"] != digest(plan):
            raise Blocked("PLAN_CHANGED: do not resume a different route")
        if self.state.get("project_id", "example") != plan.get("project_id", "example"):
            raise Blocked("STATE_PROJECT_MISMATCH")
        from .continuity import Continuity

        self.continuity = Continuity(self)
        from .evidence import StepEvidence

        self.step_evidence = StepEvidence(plan, adapter, self.path.parent)

    def save(self):
        """持久化当前状态；有副作用动作的派发状态必须先保存。"""
        atomic_json(self.path, self.state)

    def check_stop(self):
        """检查外部停止信号，在进入新观察或动作前安全退出。"""
        if self.stop_requested():
            raise Blocked("USER_STOP")

    def observe(self, step):
        """读取当前页面并核对对象身份，保存异常事实与进度心跳。"""
        self.check_stop()
        action = self.state.get("actions", {}).get(step["id"], {})
        receipt = action.get("receipt") or {}
        creation_readback = (
            step.get("after") == "created"
            and action.get("status") == "uncertain"
            and receipt.get("dispatched") is True
            and receipt.get("url") == (self.state.get("identity") or {}).get("url")
        )
        snap = self.adapter.observe(
            {
                **step,
                "bindings": self.state.get("bindings", {}),
                **(
                    {"creation_readback_url": self.state.get("latest_observed_url")}
                    if creation_readback
                    else {}
                ),
                "dispatch_choice": deepcopy(
                    self.state.get("actions", {}).get(step["id"], {}).get("candidate_snapshot")
                ),
                "dispatch_state": self.state.get("actions", {}).get(step["id"], {}).get("status"),
                "dispatch_at_ms": self.state.get("actions", {})
                .get(step["id"], {})
                .get("armed_at_ms"),
                "recovery_stage": self.state.get("actions", {})
                .get(step["id"], {})
                .get("recovery_stage", 0),
                "handoff_intent_id": self.state.get("actions", {})
                .get(step["id"], {})
                .get("handoff_intent_id"),
            },
            self.state.get("identity"),
        )
        self.last_step_observation = (step["id"], snap)
        self.step_evidence.observe(step, snap, self.state)
        from .frontend_gate import observed_frontend_version_matches

        if not observed_frontend_version_matches(self.plan, snap):
            self.state["blocked_observation"] = {
                "step": step["id"],
                "reason": "FRONTEND_OBSERVED_VERSION_MISMATCH",
                "snapshot": deepcopy(snap),
            }
            self.save()
            self.step_evidence.capture(
                step, "blocked", snap, self.state, boundary="frontend_version_mismatch"
            )
            raise Blocked("FRONTEND_OBSERVED_VERSION_MISMATCH")
        if not snap.get("identity_ok", False):
            expected = self.state.get("identity") or {}
            issue = {
                "at": datetime.now(timezone.utc).isoformat(),
                "step": step["id"],
                "expected": expected,
                "observed": snap.get("observed_identity"),
                "status": snap.get("identity_status", "changed"),
                "url": snap.get("url"),
            }
            self.state["last_identity_failure"] = issue
            self.save()
            if (
                expected.get("url")
                and snap.get("url") == expected["url"]
                and snap.get("identity_status") == "pending_render"
            ):
                if not hasattr(self, "_identity_pending_since"):
                    self._identity_pending_since = self.clock()
                if self.clock() - self._identity_pending_since < 2:
                    # 侧栏身份尚未渲染时只能继续只读等待，不能据此允许输入。
                    return {
                        **snap,
                        "after": False,
                        "ready": False,
                        "candidates": [],
                        "interrupt": None,
                    }
                raise Blocked("IDENTITY_UNRESOLVED_AFTER_READONLY_GRACE")
            raise Blocked("IDENTITY_CHANGED")
        if hasattr(self, "_identity_pending_since"):
            self.state.setdefault("identity_render_recoveries", []).append(
                {
                    "step": step["id"],
                    "elapsed_ms": round((self.clock() - self._identity_pending_since) * 1000),
                    "last_failure": self.state.get("last_identity_failure"),
                }
            )
            del self._identity_pending_since
            self.save()
        if snap.get("object_display_name"):
            self.state["object_display_name"] = snap["object_display_name"]
        if snap.get("url"):
            self.state["latest_observed_url"] = snap["url"]
        if snap.get("wait_path_mismatch"):
            diagnostic = deepcopy(snap["wait_path_mismatch"])
            self.state["blocked_observation"] = {
                "at": datetime.now(timezone.utc).isoformat(),
                "step": step["id"],
                "url": snap.get("url"),
                "reason": "WAIT_PATH_MISMATCH",
                "category": "executor",
                "diagnostic": diagnostic,
                "snapshot": deepcopy(snap),
            }
            self.save()
            self.emit("wait_path_mismatch", step=step["id"], diagnostic=diagnostic)
            raise Blocked(
                "DATA_GAP: WAIT_PATH_MISMATCH: observed output phase cannot prove editor readiness"
            )
        if snap.get("product_validation_block"):
            # 产品适配器发现明确校验阻断时保留完整现场和原派发状态。
            # 不改测试文字、不补造成功，后续独立任务由队列策略决定。
            diagnostic = deepcopy(snap["product_validation_block"])
            self.state["blocked_observation"] = {
                "at": datetime.now(timezone.utc).isoformat(),
                "step": step["id"],
                "url": snap.get("url"),
                "reason": "PRODUCT_VALIDATION_BLOCK",
                "category": "product",
                "diagnostic": diagnostic,
                "snapshot": deepcopy(snap),
            }
            self.save()
            self.emit("product_validation_block", step=step["id"], diagnostic=diagnostic)
            raise Blocked(
                "PRODUCT_VALIDATION_BLOCK: explicit UI validation prevents step completion"
            )
        if snap.get("contract_error"):
            self.state["blocked_observation"] = {
                "at": datetime.now(timezone.utc).isoformat(),
                "step": step["id"],
                "url": snap.get("url"),
                "diagnostic": snap.get("wait_diagnostic"),
                "reason": snap["contract_error"],
            }
            self.save()
            raise Blocked("OBSERVATION_CONTRACT: " + snap["contract_error"])
        if snap.get("error"):
            raise Blocked("PAGE_ERROR: " + str(snap["error"])[:160])
        self.continuity.observe(step, snap)
        return snap

    def candidate(self, step, snap):
        """按本步骤规则选择当前候选；必要时使用 judge，并保留有界判断预算。"""
        options = snap.get("candidates", [])
        semantic_required = step.get("selection_rule", {}).get("kind") == "semantic"
        if semantic_required and not step.get("allow_jev"):
            raise Blocked("SEMANTIC_SELECTION_REQUIRES_JEV")
        record = self.state.get("actions", {}).get(step["id"], {})
        label = record.get("recovery_choice_label")
        if label is not None and record.get("delivery") == "not_started":
            matched = [option for option in options if option.get("label") == label]
            if len(matched) != 1:
                raise Blocked("SAVED_CHOICE_NOT_UNIQUE_IN_CURRENT_PAGE")
            return matched[0]["id"], {
                "status": "saved_selection_revalidated",
                "label": label,
                "source": "verified pre-dispatch event failure; fresh candidate IDs only",
            }
        if len(options) == 1 and not snap.get("fallback") and not semantic_required:
            return options[0]["id"], None
        if (
            options
            and step.get("order") == "first"
            and not snap.get("fallback")
            and not semantic_required
        ):
            return options[0]["id"], None
        if options and step.get("allow_jev"):
            # Jev 的不确定判断属于正常循环结果，先按预算等待新现场；
            # 只有确实无法继续时才保存阻塞，不逐步交回 Agent。
            page = dict(snap.get("page", {}))
            if not page.get("url"):
                page["url"] = snap.get("url")
            page["observed_identity"] = snap.get("observed_identity")
            page["bound_context"] = self.hooks.judgment_context(self)
            result = self.judge(step=step, page=page, candidates=options)
            if result.get("status") == "selected":
                target = result.get("candidate_id")
                if target not in {c["id"] for c in options}:
                    raise Blocked("JEV_INVALID_ID")
                return target, result
            if (
                step.get("selection_fallback") == "first_current_eligible"
                and not snap.get("fallback")
                and not step.get("optional")
            ):
                return options[0]["id"], {
                    "status": "selected_by_order_fallback",
                    "candidate_id": options[0]["id"],
                    "source": step.get("selection_rule", {}).get("source"),
                    "jev_result": result,
                }
            if result.get("reason") == "provider_error":
                raise Blocked("JEV_PROVIDER_ERROR")
            return None, result
        return None, None

    def run_step(self, step, *, review_grace_s=0):
        """执行或恢复一个步骤，依次处理前提、目标、派发和后置条件。

        已派发或结果未知的动作只检查结果，不重放；超时和恢复次数跨重启保留。"""
        self.current_step = step
        key = step["id"]
        upload_id = None
        if step.get("op") == "upload":
            from .uploads import validate_upload

            validate_upload(step)
            # 运行身份保存在断点中，同一状态恢复不会换 ID；新运行可以有意再次上传。
            self.state.setdefault("upload_run_id", uuid.uuid4().hex)
            upload_id = digest([self.state["upload_run_id"], key, step["upload"]])
            self.save()
        attempts = self.state["actions"].get(key, {}).get("decision_attempts", 0)
        guard_retries = self.state["actions"].get(key, {}).get("guard_retries", 0)
        started = self.clock()
        record = self.state["actions"].get(key)
        if record:
            # 单调时钟的起点会随进程变化，必须另存已用时长。
            # 恢复沿用剩余预算，重启不能把超时重新计满。
            started -= record.get("elapsed", 0)
        timeout = step.get("timeout_ms", 900000) / 1000
        if record is None:
            self.state["actions"][key] = {
                "status": "waiting",
                "elapsed": 0,
                "decision_attempts": 0,
            }
            self.save()
        last_judgment_input = None
        last_judgment_at = -float("inf")
        last_save = self.clock()
        missing_since = None
        first_read = True
        ready_since = None
        waiting_for = None
        generation_check = getattr(self.hooks, "waits_for_product_generation", None)
        sample_at = self.clock()
        wait_seconds = {
            kind: (record or {}).get(kind + "_wait_s", 0)
            for kind in ("product_generation", "native_download")
        }
        if review_grace_s:
            elapsed = (record or {}).get("elapsed", 0) - sum(wait_seconds.values())
            timeout = max(timeout, elapsed) + review_grace_s
        while first_read or waiting_for or self.clock() - started - sum(wait_seconds.values()) < timeout:
            first_read = False
            snap = self.observe(step)
            record = self.state["actions"].get(key)
            observed_at = self.clock()
            if waiting_for:
                wait_seconds[waiting_for] += observed_at - sample_at
                record[waiting_for + "_wait_s"] = wait_seconds[waiting_for]
            sample_at = observed_at
            previous_wait = waiting_for
            waiting_for = None
            download = snap.get("facts", {}).get("native_download", {})
            if step.get("download") and download.get("pending_transfer") is True:
                waiting_for = "native_download"
            elif generation_check and generation_check(step, snap, record or {}):
                waiting_for = "product_generation"
            if waiting_for != previous_wait:
                for kind, phase in ((previous_wait, "settled"), (waiting_for, "wait")):
                    if kind:
                        field = "generation_wait_ms" if kind == "product_generation" else "download_wait_ms"
                        self.emit(f"{kind}_{phase}", step=key, **{field: round(wait_seconds[kind] * 1000)})
            budget_started = started + sum(wait_seconds.values())
            diagnostic = snap.get("wait_diagnostic")
            if diagnostic and record is not None:
                changed = record.get("wait_diagnostic") != diagnostic
                record["wait_diagnostic"] = diagnostic
                if changed:
                    self.emit("wait_state_changed", step=key, diagnostic=diagnostic)
            if step.get("after") == "inspected" and record is not None:
                # 保存真实不匹配供后续审核；单纯等到超时只表示未完成，
                # 不直接改写为产品缺陷或正式用例失败。
                record["last_observation"] = {
                    "url": snap.get("url"),
                    "facts": snap.get("facts", {}),
                    "competitor_observation": snap.get("competitor_observation"),
                    "after": bool(snap.get("after")),
                }
            if snap.get("after") and (
                (record and record.get("status") in {"armed", "dispatched", "uncertain"})
                or step.get("op") == "wait"
                or step.get("allow_preexisting")
                or (self.hooks.allow_auto_advance(step, snap))
            ):
                handoff_event = None
                if step.get("page_handoff"):
                    from .page_handoff import verified_handoff

                    handoff_event = verified_handoff(self.plan, step, record or {}, snap)
                    if handoff_event is None:
                        raise Blocked("PAGE_HANDOFF_OUTCOME_UNVERIFIED")
                if snap.get("identity"):
                    if (
                        self.state.get("identity")
                        and self.state["identity"] != snap["identity"]
                        and not (
                            step.get("after") == "created"
                            and record
                            and record.get("status") in {"armed", "dispatched", "uncertain"}
                        )
                    ):
                        from .page_handoff import identity_transition_allowed

                        same_tab_matches = getattr(self.adapter, "same_tab_result_matches", None)
                        same_tab_verified = (
                            same_tab_matches
                            and (record or {}).get("status") in {"armed", "dispatched", "uncertain"}
                            and same_tab_matches(step, self.state["identity"], snap)
                        )
                        if not same_tab_verified and not identity_transition_allowed(
                            self.plan, step, record or {}, snap, self.state["identity"]
                        ):
                            raise Blocked("IDENTITY_CHANGED")
                        self.state.setdefault("identity_transitions", []).append(
                            {
                                "step_id": key,
                                "from": deepcopy(self.state["identity"]),
                                "to": deepcopy(snap["identity"]),
                                **({"same_tab": True} if same_tab_verified else {
                                    "page_handoff": deepcopy(handoff_event)
                                }),
                            }
                        )
                    self.state["identity"] = snap["identity"]
                if handoff_event:
                    self.state.setdefault("page_handoffs", []).append(
                        {"step_id": key, **deepcopy(handoff_event)}
                    )
                bindings = self.state.setdefault("bindings", {})
                for name, value in snap.get("binding_updates", {}).items():
                    if name in bindings and bindings[name] != value:
                        raise Blocked("BINDING_CHANGED: " + name)
                    bindings[name] = value
                self.state["actions"][key] = {
                    **(record or {}),
                    "status": "verified",
                    "elapsed": self.clock() - started,
                    "facts": snap.get("facts", {}),
                    "competitor_observation": snap.get("competitor_observation"),
                    "verification": {
                        "observed_at": datetime.now(timezone.utc).isoformat(),
                        "condition": step["after"],
                        "condition_met": True,
                        "identity_ok": snap.get("identity_ok"),
                        "url": snap.get("url"),
                        "identity": deepcopy(self.state.get("identity")),
                        "object_display_name": self.state.get("object_display_name"),
                        "form_visible": bool(snap.get("form_visible")),
                        "input_hash": digest(
                            {
                                **self.plan.get("inputs", {}),
                                **step.get("input_overrides", {}),
                            }
                        ),
                        "bindings": deepcopy(bindings),
                        "visible_text": str(snap.get("page", {}).get("text", ""))[:1800],
                        **(
                            {"page_binding": deepcopy(snap["page_binding"])}
                            if snap.get("page_binding")
                            else {}
                        ),
                    },
                }
                if snap.get("page_binding") and any(
                    item.get("page_handoff") for item in self.plan["steps"]
                ):
                    self.state.setdefault("identity_by_step", {})[key] = {
                        "identity": deepcopy(self.state.get("identity")),
                        "page_binding": deepcopy(snap["page_binding"]),
                    }
                self.save()
                self.step_evidence.capture(
                    step, "after", snap, self.state, boundary="postcondition_verified"
                )
                self.state["actions"][key].pop("evidence_failure", None)
                self.save()
                self.emit(
                    "step_verified",
                    step=key,
                    elapsed_ms=round((self.clock() - started) * 1000),
                )
                return
            if waiting_for:
                # 已确认的生成或文件传输期间只观察。对象、错误和停止信号仍在每次 observe 核对。
                record["elapsed"] = self.clock() - started
                if self.clock() - last_save >= 1:
                    self.save()
                    last_save = self.clock()
                self.continuity.wait(step, snap, self.poll)
                continue
            if self.clock() - budget_started >= timeout:
                break  # one final read-only reconciliation, no new input
            if snap.get("interrupt"):
                handler = getattr(self.adapter, "handle_interrupt", None)
                if handler is None:
                    raise Blocked("UNSUPPORTED_INTERACTIVE_BRANCH")
                try:
                    handler(
                        snap["interrupt"],
                        self.state.get("identity"),
                        self.state.get("bindings", {}),
                        self.path.parent,
                        max(0, round((timeout - (self.clock() - budget_started)) * 1000)),
                    )
                finally:
                    self.state["actions"][key]["elapsed"] = self.clock() - started
                    self.save()
                continue
            # 已派发以及 armed 后丢回执的动作都可能已生效。
            # 接续只查后置条件，不重复点击，避免再次创建或提交。
            pending = record and record.get("status") in {
                "armed",
                "dispatched",
                "uncertain",
            }
            # 产品就绪判断也可能依赖旧定位。只扩大下一次只读观察的范围，
            # 实际派发仍要求适配器确认区域就绪、候选新鲜、对象一致。
            if (
                not pending
                and not snap.get("ready")
                and not record.get("recovery_stage")
                and step.get("allow_jev")
                and step.get("recovery")
                and step.get("semantic_fallback")
            ):
                record["recovery_stage"] = 1
                self.save()
                self.emit("target_recovery_expanded", step=key, source="locator_not_ready")
                continue
            if not snap.get("ready"):
                # 只累计连续可操作却缺目标的时间，产品生成等待仍使用步骤总预算。
                missing_since = None
            if not pending and step.get("op") != "wait" and snap.get("ready"):
                if record.get("recovery_stage") == 2:
                    # 上轮明确未派发；让 Jev 核对当前候选，即使只剩一个也可拒绝。
                    snap = {**snap, "fallback": True}
                options = snap.get("candidates", [])
                if options and not self.state["actions"][key].get("ready_observed"):
                    self.state["actions"][key]["ready_observed"] = True
                    self.emit(
                        "ready_observed",
                        step=key,
                        elapsed_ms=round((self.clock() - started) * 1000),
                    )
                if options and ready_since is None:
                    ready_since = self.clock()
                semantic_required = step.get("selection_rule", {}).get("kind") == "semantic"
                needs_judgment = (
                    (
                        len(options) > 1
                        or (bool(options) and (snap.get("fallback") or semantic_required))
                    )
                    and not (
                        record
                        and record.get("delivery") == "not_started"
                        and record.get("recovery_choice_label") is not None
                    )
                    and step.get("allow_jev")
                    and (
                        snap.get("fallback")
                        or semantic_required
                        or (len(options) > 1 and step.get("order") != "first")
                    )
                )
                if not options:
                    missing_since = self.clock() if missing_since is None else missing_since
                    if (
                        step.get("recovery")
                        and step.get("semantic_fallback")
                        and not record.get("recovery_stage")
                        and self.clock() - missing_since >= 0.6
                    ):
                        record["recovery_stage"] = 1
                        self.save()
                        self.emit(
                            "target_recovery_expanded",
                            step=key,
                            scope=step["semantic_fallback"].get("selector"),
                            source="fresh same-component candidates; no input dispatched",
                        )
                        continue
                    if (
                        self.clock() - missing_since
                        >= step.get(
                            "no_candidate_timeout_ms",
                            step.get("timeout_ms", 30000)
                            if step.get("target", {}).get("scope") == "popup"
                            else 5000,
                        )
                        / 1000
                    ):
                        raise Blocked("NO_ACTIONABLE_TARGET: " + key)
                else:
                    missing_since = None
                judgment_input = digest({"page": snap.get("page"), "options": options})
                if (
                    needs_judgment
                    and step.get("recovery")
                    and judgment_input == last_judgment_input
                ):
                    # 现场未变时复用本轮不确定结论，等待变化再判断，
                    # 避免每次 200 ms 观察都重复花费模型调用。
                    if self.clock() - last_judgment_at >= 2.5:
                        if step.get("semantic_fallback") and not record.get("recovery_stage"):
                            record["recovery_stage"] = 1
                            last_judgment_input = None
                            self.save()
                            self.emit(
                                "target_recovery_expanded",
                                step=key,
                                source="unchanged uncertain judgment; fresh component scope",
                            )
                            continue
                        raise Blocked("JEV_UNRESOLVED: unchanged target evidence " + key)
                    self.continuity.wait(step, snap, timeout - (self.clock() - budget_started))
                    continue
                decision_due = (
                    not needs_judgment
                    or judgment_input != last_judgment_input
                    or self.clock() - last_judgment_at >= step.get("jev_retry_ms", 800) / 1000
                )
                if decision_due:
                    if needs_judgment and attempts >= step.get("max_jev_attempts", 3):
                        raise Blocked("JEV_UNRESOLVED: " + key)
                    if needs_judgment:
                        attempts += 1
                        last_judgment_input, last_judgment_at = (
                            judgment_input,
                            self.clock(),
                        )
                    target, decision = self.candidate(step, snap)
                    if decision:
                        self.emit(
                            "saved_selection_reused"
                            if decision.get("status") == "saved_selection_revalidated"
                            else "jev_decision",
                            step=key,
                            decision=decision,
                            attempt=attempts,
                        )
                        self.state["actions"][key] = {
                            **(record or {}),
                            "status": "reobserving",
                            "decision_attempts": attempts,
                            "guard_retries": guard_retries,
                            "elapsed": self.clock() - started,
                        }
                        self.save()
                        if decision.get("status") == "none_match" and step.get("optional"):
                            self.state["actions"][key]["status"] = "skipped"
                            self.save()
                            self.step_evidence.capture(
                                step, "after", snap, self.state, boundary="optional_skipped"
                            )
                            return
                    if target:
                        self.check_stop()
                        if upload_id and (timeout - (self.clock() - budget_started)) * 1000 < 100:
                            raise Blocked("TIMEOUT: " + key)
                        initial_decision = (record or {}).get(
                            "initial_selection_decision",
                            (record or {}).get("selection_decision") or decision,
                        )
                        self.state["actions"][key] = {
                            **self.state["actions"].get(key, {}),
                            "status": "armed",
                            "armed_at_ms": time.time() * 1000,
                            "candidate": target,
                            "candidate_snapshot": deepcopy(
                                next(
                                    option
                                    for option in snap["candidates"]
                                    if option["id"] == target
                                )
                            ),
                            "elapsed": self.clock() - started,
                            "decision_attempts": attempts,
                            "guard_retries": guard_retries,
                            "selection_decision": decision,
                            "initial_selection_decision": initial_decision,
                            "observed_ready_to_arm_ms": round(
                                (self.clock() - ready_since) * 1000, 3
                            )
                            if ready_since is not None
                            else None,
                        }
                        if upload_id:
                            from .uploads import file_evidence

                            self.state["actions"][key].update(
                                upload_id=upload_id, upload_files=file_evidence(step["upload"])
                            )
                        if step.get("page_handoff"):
                            # 意图和派发前页面族先落盘，回执丢失只能按此意图只读核查。
                            self.state["actions"][key].update(
                                handoff_intent_id=uuid.uuid4().hex,
                                handoff_source_binding=deepcopy(snap.get("page_binding")),
                                handoff_source_url=snap.get("url"),
                            )
                        self.save()  # before browser mutation
                        self.step_evidence.capture(
                            step, "before", snap, self.state, boundary="before_dispatch"
                        )
                        self.continuity.heartbeat(step, snap, force=True)
                        try:
                            self.emit("action_armed", step=key)
                        except Exception:  # Delivery has not started at this boundary.
                            self.state["actions"][key].update(
                                status="reobserving",
                                delivery="not_started",
                                recovery_choice_label=next(
                                    option["label"]
                                    for option in snap["candidates"]
                                    if option["id"] == target
                                ),
                            )
                            self.save()
                            raise
                        try:
                            result = self.adapter.execute(
                                {
                                    **step,
                                    "bindings": self.state.get("bindings", {}),
                                    # guard 与后续只读核查使用同一个已落盘的派发尝试。
                                    # 产品可据此拒绝同epoch/step留下的旧DOM基线。
                                    "dispatch_at_ms": self.state["actions"][key]["armed_at_ms"],
                                    **(
                                        {
                                            "_native_timeout_ms": max(
                                                0,
                                                int((timeout - (self.clock() - budget_started)) * 1000),
                                            ),
                                        }
                                        if step.get("op") in {"click", "hover", "drag", "fill", "key"}
                                        else {}
                                    ),
                                    **(
                                        {
                                            "_handoff_intent_id": self.state["actions"][key][
                                                "handoff_intent_id"
                                            ]
                                        }
                                        if step.get("page_handoff")
                                        else {}
                                    ),
                                    **(
                                        {
                                            "_upload_id": upload_id,
                                            "_upload_timeout_ms": max(
                                                100,
                                                int((timeout - (self.clock() - budget_started)) * 1000),
                                            ),
                                        }
                                        if upload_id
                                        else {}
                                    ),
                                },
                                target,
                                snap,
                                self.state.get("identity"),
                            )
                        except Exception as error:  # noqa: BLE001 - unknown delivery must never replay input
                            # 传输报错可能发生在点击生效之后；先保存未知状态，
                            # 只读核查，不能重连后直接重放输入。
                            result = {
                                "dispatched": None,
                                "error_type": type(error).__name__,
                            }
                            if isinstance(error, Blocked):
                                result["reason"] = str(error)[:240]
                        if result.get("dispatched") is False:
                            guard_retries += 1
                            self.state["actions"][key]["status"] = "reobserving"
                            self.state["actions"][key]["guard_retries"] = guard_retries
                        else:
                            self.state["actions"][key]["status"] = (
                                "dispatched" if result.get("dispatched") else "uncertain"
                            )
                        self.state["actions"][key]["receipt"] = result
                        self.save()
                        self.emit("action_receipt", step=key, result=result)
                        if result.get("cleanup_required"):
                            raise Blocked("NATIVE_CLEANUP_REQUIRED: " + key)
                        if result.get("dispatched") is False and result.get("terminal"):
                            raise Blocked(
                                "ACTION_PREFLIGHT_REJECTED: "
                                + key
                                + ":"
                                + str(result.get("reason", "rejected"))
                            )
                        if result.get("dispatched") is False:
                            if (
                                step.get("op") == "click"
                                and step.get("allow_jev")
                                and step.get("selection_rule", {}).get("kind") not in {"exact", "order"}
                                and step.get("order") != "first"
                                and guard_retries >= max(1, step.get("max_guard_retries", 3))
                                and self.state["actions"][key].get("recovery_stage") != 2
                                and attempts < step.get("max_jev_attempts", 3)
                            ):
                                self.state["actions"][key]["recovery_stage"] = 2
                                self.save()
                                self.emit("target_recovery_expanded", step=key, source="guard_rejected")
                                continue
                            if guard_retries > step.get("max_guard_retries", 3):
                                raise Blocked("GUARD_BLOCKED: " + key)
                            # 控件移动或遮挡时先等一帧再观察，
                            # 不在同一旧现场中瞬间耗尽所有恢复次数。
                            self.continuity.wait(
                                step, snap, timeout - (self.clock() - budget_started)
                            )
                        # 成功回执后立即检查实际结果，避免额外固定等待。
                        continue
            if record:
                record["elapsed"] = self.clock() - started
                if self.clock() - last_save >= 1:
                    self.save()
                    last_save = self.clock()
            self.continuity.wait(step, snap, timeout - (self.clock() - budget_started))
        record = self.state["actions"].get(key, {})
        if record.get("status") in {"armed", "dispatched", "uncertain"}:
            record["status"] = "uncertain"
        record["elapsed"] = self.clock() - started
        self.state["actions"][key] = record
        self.save()
        raise Blocked("TIMEOUT: " + key)

    def _judge_page_stop(self, step, error):
        """用当前对象复核一次页面停顿，留存模型前后的观察。"""
        from .block_review import PAGE_REASONS, page_evidence
        from .rpc_transport import RpcTransportError

        reason = str(error).split(":", 1)[0]
        if reason not in PAGE_REASONS and reason != "JEV_PROVIDER_ERROR":
            return False
        key = step["id"]
        self.state["block_review"] = {"state": "awaiting_jev", "reason": reason, "step_id": key}
        observation = self.last_step_observation
        if (
            not self.block_judge
            or not observation
            or observation[0] != key
            or observation[1].get("identity_ok") is not True
            or reason == "JEV_PROVIDER_ERROR"  # 同一模型传输刚失败，此处不立即再请求。
        ):
            self.save()
            return False
        action = self.state["actions"].get(key, {})
        before = page_evidence(step, observation[1], action)
        history = self.state.setdefault("block_review_history", [])
        path = self.path.parent / "evidence" / f"jev-block-{len(history) + 1:03d}.json"
        trace = {"reason": reason, "step_id": key, "before": before}
        history.append({"step_id": key, "file": str(path), "reason": reason})
        atomic_json(path, trace)
        self.save()
        self.emit("block_review_started", step=key, reason=reason, evidence=str(path))
        result = self.block_judge(reason=reason, evidence=before)
        trace["judgment"] = result
        atomic_json(path, trace)
        decision = result.get("decision", "uncertain")
        # “可能还在加载”只购买一次只读等待；模型不确定不能直接触发输入。
        wait_hint = decision == "wait" or (
            result.get("raw_choice") == "wait" and result.get("model_call_count") == 1
        )
        if wait_hint:
            self.emit("block_review_waiting", step=key)
        deadline = self.clock() + 8
        scene_changed = False
        observed_after = None
        after = None
        while True:
            try:
                observed_after = self.observe(step)
                after = page_evidence(step, observed_after, action)
            except Blocked as after_error:
                observed_after = None
                signal = str(after_error).split(":", 1)[0]
                trace["after_error"] = signal
                if signal not in PAGE_REASONS:
                    atomic_json(path, trace)
                    self.state.pop("block_review", None)
                    raise
                current = self.last_step_observation
                if current and current[0] == key and current[1].get("identity_ok") is True:
                    after = page_evidence(step, current[1], action)
            except RpcTransportError as after_error:
                trace["after_error"] = str(after_error).split(":", 1)[0]
                atomic_json(path, trace)
                self.state.pop("block_review", None)
                raise
            if after is not None:
                trace["after"] = after
                scene_changed = any(
                    before[field] != after[field]
                    for field in (
                        "url", "visible_text", "ready", "after", "candidates", "product_check",
                        "observation_issue",
                    )
                )
            remaining = deadline - self.clock()
            if not wait_hint or remaining <= 0 or (scene_changed and observed_after):
                break
            self.sleep(min(0.5, remaining))
        confirmed = (
            decision == "blocked"
            and result.get("model_call_count") == 1
            and after is not None
            and not scene_changed
        )
        state = "judged" if confirmed else "awaiting_jev"
        review = {
            "state": state,
            "reason": reason,
            "step_id": key,
            "decision": decision,
            "evidence": str(path),
            "model_call_count": result.get("model_call_count", 0),
            "scene_changed": scene_changed,
        }
        self.state["block_review"] = review
        history[-1].update(decision=decision, model_call_count=review["model_call_count"])
        trace["review"] = review
        atomic_json(path, trace)
        self.save()
        self.emit("block_review_finished", step=key, review=review)
        return bool(observed_after and (decision in {"ready", "wait"} or scene_changed))

    def _run_step_with_block_review(self, step):
        """只有通过正常页面护栏后才继续，原派发状态始终保留。"""
        try:
            self.run_step(step)
        except Blocked as error:
            if not self._judge_page_stop(step, error):
                raise
            try:
                self.run_step(step, review_grace_s=8)
            except Blocked as retry_error:
                from .block_review import PAGE_REASONS

                reason = str(retry_error).split(":", 1)[0]
                self.state["block_review"].update(
                    state="awaiting_jev" if reason in PAGE_REASONS else "mechanical",
                    recovery_reason=reason,
                )
                raise

    def run(self):
        """按保存的 index 连续推进；已核验步骤跳过，阻塞时先落盘再通知调用方。"""
        if self.state["status"] == "completed":
            return self.state
        self.state["status"] = "running"
        self.state.pop("reason", None)
        self.state.pop("block_review", None)
        self.save()
        self.continuity.heartbeat(force=True)
        try:
            for key, record in self.state["actions"].items():
                if record.get("receipt", {}).get("cleanup_required"):
                    raise Blocked("NATIVE_CLEANUP_REQUIRED: " + key)
            while self.state["index"] < len(self.plan["steps"]):
                self.check_stop()
                step = self.plan["steps"][self.state["index"]]
                self.current_step = step
                self.last_step_observation = None
                self.state.pop("block_review", None)
                if self.hooks.before_step(self, step):
                    continue
                record = self.state["actions"].get(step["id"], {})
                if record.get("status") in {"verified", "skipped"} and record.get(
                    "evidence_failure"
                ):
                    # 业务已经核验，接续只补当前现场的证据，绝不重新派发该动作。
                    # recover_after会再核对原核验URL、身份与后置条件，并标明恢复时点。
                    snapshot = self.observe(step)
                    self.step_evidence.recover_after(step, snapshot, self.state)
                    record.pop("evidence_failure", None)
                    self.save()
                elif record.get("status") not in {"verified", "skipped"}:
                    self._run_step_with_block_review(step)
                self.state["index"] += 1
                self.save()
            self.state["status"] = "completed"
            self.state.pop("block_review", None)
            self.emit("completed", identity=self.state.get("identity"))
        except Exception as error:
            from .evidence import RequiredStepEvidenceError

            if isinstance(error, RequiredStepEvidenceError):
                record = self.state["actions"].setdefault(error.step_id, {})
                record["evidence_failure"] = {
                    "phase": error.phase,
                    "reason": error.reason,
                    "business_verified": error.business_verified,
                    "dispatched": error.dispatched,
                }
                if error.phase == "before" and record.get("status") not in {
                    "verified",
                    "skipped",
                }:
                    record.update(status="reobserving", delivery="not_started")
            self.state["status"] = "blocked"
            self.state["reason"] = (str(error).strip() or type(error).__name__)[:300]
            self.state.setdefault(
                "block_review",
                {"state": "mechanical", "reason": self.state["reason"].split(":", 1)[0]},
            )
            self.state["failure_details"] = {
                "error_type": type(error).__name__,
                "step_index": self.state["index"],
                "step_id": self.current_step.get("id"),
                "frames": [
                    {
                        "file": frame.filename,
                        "line": frame.lineno,
                        "function": frame.name,
                    }
                    for frame in traceback.extract_tb(error.__traceback__)[-8:]
                ],
            }
            self.save()
            self.emit("blocked", reason=self.state["reason"], step_index=self.state["index"])
            self.save()
            raise
        finally:
            self.step_evidence.finish(self.state)
            self.continuity.heartbeat(force=True)
        self.save()
        return self.state
