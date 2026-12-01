"""在接触浏览器前检查计划字段、等待预算、步骤约束和产品输入契约。"""


def validate(plan):
    """校验通用计划字段，再让产品适配器检查业务限制；失败抛出 Blocked。"""
    from .evidence import validate_evidence_policy
    from .execution_policy import validate_execution_policy

    validate_execution_policy(plan)
    validate_evidence_policy(plan.get("evidence_policy"))
    if "browser_policy" in plan:
        policy = plan["browser_policy"]
        if (
            not isinstance(policy, dict)
            or set(policy) != {"version", "background_new_tabs", "close_owned_children"}
            or type(policy["version"]) is not int
            or policy["version"] != 1
            or policy["background_new_tabs"] is not True
            or policy["close_owned_children"] is not True
        ):
            raise ValueError("INVALID_SHARED_BROWSER_POLICY")
    if "entry_guard" in plan:
        from .entry_guard import validate_entry_guard
        from .projects import load_project

        project = load_project(plan.get("project_id", "example"))
        validate_entry_guard(plan["entry_guard"], plan["environment"], project.accepts_url)
    if plan.get("input_preparation") is not None:
        from .input_preparation import _has_marker

        policy = plan["input_preparation"]
        if (
            not isinstance(policy, dict)
            or policy.get("strategy") != "plan_first"
            or policy.get("runtime_generation") is not False
            or plan.get("auxiliary_review") is not None
            or _has_marker({"inputs": plan.get("inputs"), "steps": plan.get("steps")})
        ):
            raise ValueError("Execution requires fully prepared literal inputs")
    required = {"environment", "start_url", "inputs", "steps", "poll_ms"}
    if not required <= plan.keys() or plan["poll_ms"] != 200:
        raise ValueError("Route requires environment, start_url, inputs, steps and poll_ms=200")
    if not plan["start_url"].startswith(plan["environment"]):
        raise ValueError("Start page does not belong to authorized environment")
    if not plan["steps"] or len({s["id"] for s in plan["steps"]}) != len(plan["steps"]):
        raise ValueError("Steps must be nonempty with unique IDs")
    creates = [s for s in plan["steps"] if s.get("after") == "created"]

    # 一些产品在文件输入 change 时直接创建对象；仍同时占用创建和上传额度，
    # 必须显式声明，不能把普通文件选择自动推断成创建。
    def creation_trigger(step):
        return step["op"] == "click" or (
            step["op"] == "upload"
            and step.get("effects", {}).get("creates_object") is True
            and step.get("effects", {}).get("real_backend_write") is True
        )

    if len(creates) > 1 or any(
        s["id"] != "create-once" or not creation_trigger(s) for s in creates
    ):
        raise ValueError("One creation maximum, with budget-tracked create-once ID")
    for step in plan["steps"]:
        from .operation_ledger import operation_units

        operation_units(step)
        from .window_display import changes_window_display

        changes_window_display(step)
        if "document_reload" in step:
            from urllib.parse import urlsplit

            reload = step["document_reload"]
            expected = urlsplit(reload.get("expected_url", "")) if isinstance(reload, dict) else None
            environment = urlsplit(plan["environment"])
            if (
                not isinstance(reload, dict)
                or set(reload) != {"version", "expected_url", "no_unknown_business_submission"}
                or reload["version"] != 1
                or reload["no_unknown_business_submission"] is not True
                or step["op"] != "click"
                or step.get("effects", {}).get("real_backend_write") is not False
                or expected is None
                or (expected.scheme, expected.netloc) != (environment.scheme, environment.netloc)
                or expected.username is not None or expected.password is not None
            ):
                raise ValueError("DOCUMENT_RELOAD_SAME_ORIGIN_AND_NO_UNKNOWN_ACK_REQUIRED")
        if "uploads_file" in (step.get("effects") or {}):
            from .operation_ledger import click_uploads_file

            click_uploads_file(step)
        if step.get("download") is not None:
            from .downloads import validate_download

            validate_download(step, plan["environment"])
        dom_specs = [
            step.get("target"),
            step.get("drag_target"),
            *(step.get("preconditions_checks") or []),
            *(step.get("expect") or []),
        ]
        for spec in dom_specs:
            if isinstance(spec, dict) and "title" in spec:
                if (
                    not isinstance(spec["title"], str)
                    or not spec["title"]
                    or len(spec["title"]) > 256
                ):
                    raise ValueError("DOM_TITLE_MUST_BE_NONEMPTY_STRING")
        if step["op"] not in {
            "click",
            "hover",
            "drag",
            "fill",
            "key",
            "fill_batch",
            "wait",
            "upload",
            "switch_page",
        } or not step.get("after"):
            raise ValueError(
                "Every step requires a supported operation and an explicit postcondition"
            )
        from .page_handoff import validate_page_handoff

        validate_page_handoff(step, plan["environment"], plan.get("project_id"))
        from .named_preview import validate_named_preview

        validate_named_preview(step)
        if step["op"] in {"hover", "drag"} and step.get("allow_preexisting"):
            raise ValueError(step["op"].upper() + "_REQUIRES_FRESH_POSTCONDITION")
        if step["op"] == "drag":
            if not all(
                isinstance(step.get(field), dict)
                and isinstance(step[field].get("selector"), str)
                and step[field]["selector"].strip()
                for field in ("target", "drag_target")
            ):
                raise ValueError("DRAG_REQUIRES_TWO_TARGETS")
        elif "drag_target" in step:
            raise ValueError("DRAG_TARGET_REQUIRES_DRAG")
        if step["op"] == "upload":
            from .uploads import validate_upload

            validate_upload(step)
            if not isinstance(step.get("target"), dict) or not step["target"].get("selector"):
                raise ValueError("UPLOAD_TARGET_REQUIRED")
            if step.get("allow_preexisting"):
                raise ValueError("UPLOAD_CANNOT_ACCEPT_UNBOUND_PREEXISTING_RESULT")
        if step["after"] == "inspected":
            assertions = step.get("assertions", [])
            if step["op"] != "wait" or not assertions:
                raise ValueError("Inspection must be read-only with explicit checks")
            for check in assertions:
                if set(check) - {
                    "target",
                    "count",
                    "text",
                    "absent_text",
                    "disabled",
                    "value",
                }:
                    raise ValueError("Unknown inspection field; do not ignore a check")
                scope = check.get("target", {}).get("scope")
                if scope not in {"modal", "document", "form", "popup"} and not (
                    isinstance(scope, str) and scope.startswith("row:") and len(scope) > 4
                ):
                    raise ValueError("Inspection scope must be explicit")
                if "disabled" in check and type(check["disabled"]) is not bool:
                    raise ValueError("Disabled assertion must be boolean")
                if any(
                    key in check and not isinstance(check[key], str)
                    for key in ["text", "absent_text", "value"]
                ):
                    raise ValueError("Text/value assertions must be literal strings")
                if (
                    type(check.get("count")) is not int
                    or check["count"] < 0
                    or not check.get("target", {}).get("selector")
                ):
                    raise ValueError("Inspection requires scoped locator and exact count")
                if check["count"] == 0 and set(check) - {"target", "count"}:
                    raise ValueError("Cannot assert field/text on missing nodes")
    from .projects import load_project

    project = load_project(plan.get("project_id", "example"))
    supported_fields = getattr(project.adapter, "supported_dom_filter_fields", frozenset())
    for step in plan["steps"]:
        specs = [
            step.get("target"),
            step.get("drag_target"),
            *(step.get("preconditions_checks") or []),
            *(step.get("expect") or []),
        ]
        if any(isinstance(spec, dict) and "title" in spec for spec in specs):
            if "title" not in supported_fields:
                raise ValueError("DOM_TITLE_NOT_SUPPORTED_BY_PRODUCT")
    if not project.accepts_url(plan["start_url"]):
        raise ValueError("Project environment not allowed")
    project.adapter.validate_plan(plan)
    expected_ids = [expected.get("id") for expected in plan.get("case_expectations", [])]
    if len(expected_ids) != len(set(expected_ids)):
        raise ValueError("Independent expectation IDs must be unique in a plan")
    for step in plan["steps"]:
        for expected_id in step.get("expectation_ids", []):
            expected = next(
                (e for e in plan.get("case_expectations", []) if e.get("id") == expected_id),
                None,
            )
            if not expected or expected["step_id"] != step["id"]:
                raise ValueError("Checkpoint does not map to its independent expectation")
    for expected in plan.get("case_expectations", []):
        if not {"case_id", "id", "original", "step_id", "method", "condition"} <= expected.keys():
            raise ValueError("Expectation must retain original text and explicit check mapping")
        mapped = next((s for s in plan["steps"] if s["id"] == expected["step_id"]), None)
        if (
            not mapped
            or mapped["after"] != expected["condition"]
            or expected["case_id"] not in plan.get("case_ids", [])
        ):
            raise ValueError("Expectation mapping does not match plan")
