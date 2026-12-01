"""统一检查新路线入口，必要时在原标签页导航一次，再执行同一份Action计划。

产品仅配置兜底URL；就绪复用首个Action观察。接续、对象绑定和未知导航不重置。
"""

import copy
import json
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .engine import Blocked, atomic_json, digest
from .javascript_expression import expression_source
from .rpc_transport import RpcTransportError

PAGE_SOURCE = expression_source(Path(__file__).with_name("entry_guard_page.js").read_text())
DEFAULTS = {"version": 1, "initial_wait_ms": 1500, "recovery_wait_ms": 10000}


def validate_entry_guard(policy, environment, accepts_url):
    """检查唯一恢复地址和有限等待；拒绝跨产品、凭据、越界路径和自由脚本。"""
    if not isinstance(policy, dict) or set(policy) != {*DEFAULTS, "fallback_url"}:
        raise Blocked("ENTRY_GUARD_INVALID_POLICY")
    if type(policy["version"]) is not int or policy["version"] != 1:
        raise Blocked("ENTRY_GUARD_INVALID_POLICY")
    for key, lower, upper in (("initial_wait_ms", 0, 5000), ("recovery_wait_ms", 100, 30000)):
        if type(policy[key]) is not int or not lower <= policy[key] <= upper:
            raise Blocked("ENTRY_GUARD_INVALID_WAIT")
    url = policy["fallback_url"]
    if not isinstance(url, str) or not url:
        raise Blocked("ENTRY_GUARD_INVALID_URL")
    target, allowed = urlsplit(url), urlsplit(environment)
    prefix = allowed.path.rstrip("/")
    if (
        target.scheme not in {"http", "https"}
        or target.username
        or target.password
        or not accepts_url(url)
        or (target.scheme, target.netloc) != (allowed.scheme, allowed.netloc)
        or (prefix and target.path != prefix and not target.path.startswith(prefix + "/"))
    ):
        raise Blocked("ENTRY_GUARD_URL_OUTSIDE_PRODUCT")


def bound_entry_is_public(plan, adapter):
    """由产品区分公共页面身份与既有业务对象。"""
    public_entry = getattr(adapter, "public_entry_page", None)
    return bool(
        not plan.get("initial_bindings")
        and not plan.get("baseline_binding")
        and public_entry
        and public_entry(plan)
    )


def compile_entry_guard(spec, project):
    """把产品配置解析为本计划入口策略；默认使用本任务已确定的start_url。"""
    configured = project.config.get("entry_guard")
    if configured is None:
        return None  # 旧产品或冻结计划继续保持原行为，不隐式扩大导航权限。
    adapter = getattr(project, "adapter", None)
    if getattr(adapter, "public_entry_page", None) and not bound_entry_is_public(spec, adapter):
        return None
    if not isinstance(configured, dict):
        raise Blocked("ENTRY_GUARD_INVALID_POLICY")
    policy = {**DEFAULTS, **copy.deepcopy(configured)}
    if policy.get("fallback_url") == "{start_url}":
        policy["fallback_url"] = spec["start_url"]
    validate_entry_guard(policy, spec["environment"], project.accepts_url)
    return policy


def entry_observation_ready(step, snapshot):
    """先核对允许复用的完整完成态，否则要求身份、前提与候选；等待须满足后置条件。"""
    diagnostics = (
        "error",
        "contract_error",
        "product_validation_block",
        "interrupt",
    )
    if any(snapshot.get(key) for key in diagnostics):
        raise Blocked("ENTRY_GUARD_EXPLICIT_PAGE_DIAGNOSTIC")
    if snapshot.get("identity_ok") is not True:
        return False
    if snapshot.get("wait_path_mismatch"):
        return False
    details = snapshot.get("wait_diagnostic", {})
    # 已满足后置条件时，旧的操作前提可能已经消失（例如编辑框已打开）。
    # 先核对幂等完成态，只接受当前身份、已就绪页面和正确目标路线，保留现有草稿。
    # 若仍先要求 before_ok，会把正常接续误判为异常，并进入草稿保护阻塞。
    if step.get("allow_preexisting") and snapshot.get("after") is True:
        return all(
            snapshot.get(key, details.get(key)) is not False
            for key in ("page_ready", "expect_route_ok")
        )
    # 点击前应检查当前路线；目标路线要等动作派发后才能出现。
    # 把 expect_route_ok 当成点击前提，会误把正常的跨页面动作判为未就绪。
    required = ("route_ok", "page_ready", "before_ok")
    if step["op"] == "wait":
        required += ("expect_route_ok",)
    if any(snapshot.get(key, details.get(key)) is False for key in required):
        return False
    if step["op"] == "wait":
        return snapshot.get("after") is True
    return snapshot.get("ready") is True and bool(snapshot.get("candidates"))


def context_would_be_lost(source, destination):
    """同一路径上的参数可能绑定草稿或来源，恢复入口不得悄然抹掉它们。"""
    current, fallback = urlsplit(source), urlsplit(destination)
    return (current.scheme, current.netloc, current.path) == (
        fallback.scheme,
        fallback.netloc,
        fallback.path,
    ) and (
        parse_qs(current.query, keep_blank_values=True)
        != parse_qs(fallback.query, keep_blank_values=True)
        or current.fragment != fallback.fragment
    )


def ensure_entry_ready(
    session, current_url, run_dir, prior, *, clock=time.monotonic, sleep=time.sleep
):
    """新任务就绪则直行，否则安全导航一次；失败留账本，不清断点或重放完整路线。"""
    policy = session.plan.get("entry_guard")
    if policy is None:
        return None
    bound = session.plan.get("initial_identity")
    if (
        prior
        or session.plan.get("initial_bindings")
        or session.plan.get("baseline_binding")
        or (bound and not bound_entry_is_public(
            session.plan, getattr(session.project, "adapter", None),
        ))
    ):
        return {"status": "resume_or_bound_object_preserved", "navigations": 0}
    validate_entry_guard(policy, session.plan["environment"], session.project.accepts_url)
    if "pinned_page" not in session.capabilities:
        raise Blocked("ENTRY_GUARD_REQUIRES_PINNED_PAGE")
    binding = getattr(session, "entry_page_binding", None)
    if binding and binding.get("active_target_id") != binding.get("root_target_id"):
        raise Blocked("ENTRY_GUARD_CHILD_PAGE_REQUIRES_RECONCILIATION")
    step = session.plan["steps"][0]
    path = Path(run_dir) / "entry-guard.json"
    record = json.loads(path.read_text()) if path.exists() else {}
    session.entry_guard_attempt = record
    if record and record.get("plan_hash") != digest(session.plan):
        raise Blocked("ENTRY_GUARD_PLAN_CHANGED")
    target_id = binding.get("root_target_id") if binding else None
    if record.get("target_id") and target_id != record["target_id"]:
        raise Blocked("ENTRY_GUARD_TARGET_CHANGED")
    if target_id:
        record["target_id"] = target_id
    started = clock()

    def save(status, **details):
        record.update(status=status, elapsed_ms=round((clock() - started) * 1000), **details)
        atomic_json(path, record)

    def probe(operation, source_url, target_url=None):
        args = {"operation": operation, "source_url": source_url, "target_url": target_url}
        expression = "(" + PAGE_SOURCE + ")(" + json.dumps(args) + ")"
        return session.entry_guard_eval(source_url, expression)

    def observe_until(milliseconds, *, recovered=False):
        deadline = clock() + milliseconds / 1000
        while True:
            try:
                snapshot = session.observe(step, None)
            except RpcTransportError as error:
                diagnostic = error.diagnostic
                try:
                    body = json.loads(diagnostic.get("body_excerpt", ""))
                except (TypeError, ValueError):
                    body = {}
                if not (
                    recovered
                    and diagnostic.get("operation") == "eval.observe"
                    and diagnostic.get("http_status") == 500
                    and not diagnostic.get("body_truncated")
                    and body.get("reason") == "pinned_tab_url_mismatch"
                ):
                    raise
                remaining = deadline - clock()
                if remaining <= 0:
                    return None
                sleep(min(0.2, remaining))
                continue
            record["last_observation"] = {
                "url": snapshot.get("url"),
                "identity_ok": snapshot.get("identity_ok"),
                "ready": snapshot.get("ready"),
                "after": snapshot.get("after"),
                "candidate_count": len(snapshot.get("candidates") or []),
            }
            if entry_observation_ready(step, snapshot):
                if not recovered:
                    return snapshot
                facts = probe("inspect", snapshot["url"])
                observed, expected = (
                    urlsplit(facts.get("url", snapshot["url"])),
                    urlsplit(policy["fallback_url"]),
                )
                expected_query = parse_qs(expected.query, keep_blank_values=True)
                actual_query = parse_qs(observed.query, keep_blank_values=True)
                destination_matches = (
                    (observed.scheme, observed.netloc, observed.path)
                    == (expected.scheme, expected.netloc, expected.path)
                    and all(actual_query.get(key) == value for key, value in expected_query.items())
                    and (not expected.fragment or observed.fragment == expected.fragment)
                )
                if facts["epoch"] != record.get("source_epoch") and destination_matches:
                    return snapshot
            remaining = deadline - clock()
            if remaining <= 0:
                return None
            sleep(min(0.2, remaining))

    # 已派发或回执未知的入口导航，只核查结果，重启进程也不会再次导航。
    if record.get("navigation_attempted"):
        if observe_until(policy["recovery_wait_ms"], recovered=True):
            save("reconciled", navigations=1)
            return record
        save("blocked_unknown_navigation")
        raise Blocked("ENTRY_GUARD_PREVIOUS_NAVIGATION_UNRESOLVED")
    record.update(plan_hash=digest(session.plan), fallback_url=policy["fallback_url"])
    try:
        snapshot = observe_until(policy["initial_wait_ms"])
        if snapshot:
            save("ready_without_navigation", navigations=0)
            return record
        source = record.get("last_observation", {}).get("url") or current_url
        safety = probe("inspect", source)
        record["safety"] = safety
        if safety.get("safe") is not True:
            raise Blocked("ENTRY_GUARD_UNSAVED_OR_BUSY_PAGE")
        if context_would_be_lost(source, policy["fallback_url"]):
            raise Blocked("ENTRY_GUARD_CONTEXT_WOULD_BE_LOST")
        if (
            urlsplit(source).path == urlsplit(policy["fallback_url"]).path
            and safety.get("application_content") is True
        ):
            raise Blocked("ENTRY_GUARD_SAME_PAGE_MAY_CONTAIN_DRAFT")
        save("armed", navigation_attempted=True, source_url=source, source_epoch=safety["epoch"])
        receipt = probe("navigate", source, policy["fallback_url"])
        save("dispatched" if receipt.get("dispatched") is True else "rejected", receipt=receipt)
        if receipt.get("dispatched") is not True:
            raise Blocked("ENTRY_GUARD_NAVIGATION_REJECTED")
        if not observe_until(policy["recovery_wait_ms"], recovered=True):
            raise Blocked("ENTRY_GUARD_TARGET_NOT_READY")
        save("ready_after_navigation", navigations=1)
        return record
    except Exception as error:
        save("blocked", reason=str(error) if isinstance(error, Blocked) else type(error).__name__)
        raise
