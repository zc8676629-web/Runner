"""校验显式后台页面交接及其身份变更凭据，不连接浏览器、不搜索同站标签。

浏览器层负责单次派发与owned页面族；这里把固定计划、持久意图和真实观察关联，
防止目标URL相似或旧标签存在就被当成本次交接。未声明的身份变化继续拒绝。
"""

from urllib.parse import parse_qs, parse_qsl, urlsplit


def child_provenance_verified(child):
    """接受原生opener或worker验证的受控后台创建；新类型必须有独立创建标记。"""
    lineage = child.get("lineage")
    return lineage in {"page_opener", "cdp_opener_id"} or (
        lineage == "guarded_background_create" and child.get("background_creation_verified") is True
    )


def permitted_cross_origin_handoff(spec, environment, project_id):
    """目标的站点和路径必须来自固定项目配置，并绑定完整来源页。"""
    if not project_id or spec.get("project_id") != project_id:
        return False
    from .projects import load_project

    source = urlsplit(spec["source_url"])
    origin = urlsplit(environment)
    target = urlsplit(spec["expected_url"])
    return (
        source.scheme == target.scheme == "https"
        and (source.scheme, source.netloc) == (origin.scheme, origin.netloc)
        and (source.scheme, source.netloc) != (target.scheme, target.netloc)
        and any(
            rule["source_url"] == spec["source_url"]
            and rule["target_origin"] == f"{target.scheme}://{target.netloc}"
            and target.path in rule["target_paths"]
            for rule in load_project(project_id).config.get("cross_origin_page_handoffs", [])
        )
    )


def validate_page_handoff(step, environment, project_id=None):
    """校验v1交接声明，返回原声明或None；非法协议抛ValueError，不改写输入。"""
    spec = step.get("page_handoff")
    if spec is None:
        if step.get("op") == "switch_page":
            raise ValueError("PAGE_HANDOFF_DECLARATION_REQUIRED")
        return None
    if not isinstance(spec, dict) or type(spec.get("version")) is not int or spec["version"] != 1:
        raise ValueError("INVALID_PAGE_HANDOFF_SPEC")
    mode = spec.get("mode")
    if mode == "return_parent":
        if step.get("op") != "switch_page" or set(spec) != {"version", "mode"}:
            raise ValueError("INVALID_PAGE_HANDOFF_RETURN")
    elif mode == "new_child":
        cross = "source_url" in spec or "project_id" in spec
        if (
            step.get("op") != "click"
            or set(spec) - {"version", "mode", "expected_url", "timeout_ms", "source_url", "project_id"}
            or cross and not all(isinstance(spec.get(key), str) for key in ("source_url", "project_id"))
            or not isinstance(spec.get("expected_url"), str)
            or type(spec.get("timeout_ms", 5000)) is not int
            or not 1 <= spec.get("timeout_ms", 5000) <= 10000
        ):
            raise ValueError("INVALID_PAGE_HANDOFF_CHILD")
        try:
            expected, origin = urlsplit(spec["expected_url"]), urlsplit(environment)
            query_keys = [key for key, _ in parse_qsl(expected.query, keep_blank_values=True)]
            if (
                expected.scheme not in {"http", "https"}
                or expected.username
                or expected.password
                or (cross and not permitted_cross_origin_handoff(spec, environment, project_id))
                or (not cross and (expected.scheme, expected.netloc) != (origin.scheme, origin.netloc))
                or not expected.path.startswith("/")
                or expected.path == "/"
                or expected.fragment
                or len(query_keys) != len(set(query_keys))
            ):
                raise ValueError("PAGE_HANDOFF_TARGET_OUTSIDE_ENVIRONMENT")
        except (TypeError, ValueError) as error:
            raise ValueError("PAGE_HANDOFF_TARGET_OUTSIDE_ENVIRONMENT") from error
    else:
        raise ValueError("INVALID_PAGE_HANDOFF_MODE")
    return spec


def _family(value):
    rows = value.get("family") if isinstance(value, dict) else None
    if not isinstance(rows, list) or not rows:
        return None
    result = {}
    for row in rows:
        target = row.get("target_id") if isinstance(row, dict) else None
        if not isinstance(target, str) or not target or target in result:
            return None
        result[target] = row
    return result


def _matches_url(observed, expected):
    try:
        actual, planned = urlsplit(observed), urlsplit(expected)
        return (
            not actual.username
            and not actual.password
            and (actual.scheme, actual.netloc, actual.path)
            == (planned.scheme, planned.netloc, planned.path)
            and all(
                parse_qs(actual.query, keep_blank_values=True).get(k) == v
                for k, v in parse_qs(planned.query, keep_blank_values=True).items()
            )
        )
    except (TypeError, ValueError):
        return False


def same_managed_target(expected, current):
    """核对当前受管target及不可变祖先谱系；同URL的另一页不构成证据恢复。"""
    before, after = _family(expected), _family(current)
    if not before or not after:
        return False
    root = expected.get("root_target_id")
    target = expected.get("active_target_id")
    if root != current.get("root_target_id") or target != current.get("active_target_id"):
        return False
    seen = set()
    while target:
        if target in seen or target not in before or target not in after:
            return False
        seen.add(target)
        a, b = before[target], after[target]
        if a.get("parent_target_id") != b.get("parent_target_id"):
            return False
        if target == root:
            return a.get("parent_target_id") is None
        if any(
            a.get(field) != b.get(field) or not a.get(field)
            for field in (
                "creation_verified",
                "creation_fence_id",
                "command_id",
                "intent_id",
                "opener_target_id",
            )
        ):
            return False
        if a.get("lineage") != b.get("lineage") or (
            a.get("lineage") == "guarded_background_create"
            and (
                a.get("background_creation_verified") is not True
                or b.get("background_creation_verified") is not True
            )
        ):
            return False
        target = a.get("parent_target_id")
    return False


def verified_handoff(plan, step, record, snapshot):
    """返回与本次armed意图匹配的交接事实；回执丢失时只读重核，不重放点击。"""
    spec = validate_page_handoff(step, plan["environment"], plan.get("project_id"))
    if spec is None or not record.get("handoff_intent_id"):
        return None
    observed = snapshot.get("page_binding")
    before = record.get("handoff_source_binding")
    family, previous_family = _family(observed), _family(before)
    if not family or not previous_family:
        return None
    event = (record.get("receipt") or {}).get("page_handoff")
    if not isinstance(event, dict):
        last = observed.get("last_handoff")
        event = {**observed, **last} if isinstance(last, dict) else None
    if not isinstance(event, dict):
        return None
    source, target = event.get("source_target_id"), event.get("target_id")
    root = observed.get("root_target_id")
    if (
        event.get("intent_id") != record["handoff_intent_id"]
        or not isinstance(event.get("handoff_id"), str)
        or not event["handoff_id"]
        or not isinstance(event.get("command_id"), str)
        or not event["command_id"]
        or event.get("status") not in {"bound", "returned_parent"}
        or root != before.get("root_target_id")
        or root != event.get("root_target_id")
        or root not in family
        or source != before.get("active_target_id")
        or target != observed.get("active_target_id")
        or event.get("active_target_id") != target
        or source == target
        or target not in family
        or source not in family
        or family[root].get("parent_target_id") is not None
        or not _matches_url(snapshot.get("url"), event.get("url"))
    ):
        return None
    if spec["mode"] == "new_child":
        child = family[target]
        if (
            event["status"] != "bound"
            or target in previous_family
            or child.get("parent_target_id") != source
            or child.get("opener_target_id") != source
            or child.get("creation_verified") is not True
            or not child_provenance_verified(child)
            or ("source_url" in spec and child.get("lineage") != "guarded_background_create")
            or child.get("intent_id") != record["handoff_intent_id"]
            or child.get("creation_fence_id") != event["handoff_id"]
            or child.get("command_id") != event["command_id"]
            or not _matches_url(child.get("expected_url"), spec["expected_url"])
            or not _matches_url(snapshot.get("url"), spec["expected_url"])
        ):
            return None
    elif (
        event["status"] != "returned_parent"
        or source not in previous_family
        or previous_family[source].get("parent_target_id") != target
        or target not in previous_family
    ):
        return None
    return event


def identity_transition_allowed(plan, step, record, snapshot, previous_identity):
    """只有受控页面谱系与产品身份URL验证同时成立，才允许项目/子对象间切换。"""
    event = verified_handoff(plan, step, record, snapshot)
    if not event or not snapshot.get("identity_ok") or not previous_identity:
        return False
    from .case_evidence import proof_identity_matches

    inputs = {**plan.get("inputs", {}), **step.get("input_overrides", {})}
    source_url = record.get("handoff_source_url")
    return bool(
        source_url
        and proof_identity_matches(plan, previous_identity, source_url, inputs)
        and proof_identity_matches(plan, snapshot.get("identity"), snapshot.get("url"), inputs)
    )
