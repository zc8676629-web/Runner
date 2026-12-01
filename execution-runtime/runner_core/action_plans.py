"""把业务 Action 与本批输入编译为可执行计划，并冻结运行代码。

编译时校验引用和哈希；运行中只使用已固定版本，避免修复影响正在执行的任务。"""

import copy
import hashlib
import json
import shutil
from pathlib import Path

from .engine import Blocked, atomic_json, digest

ROOT = Path(__file__).resolve().parents[1]
# 新冻结包必须固定公共Node实际执行源；不通配历史兼容实现、依赖或私有配置。
NODE_EXECUTION_FILES = (
    "browser-worker.mjs",
    "webkit-browser.mjs",
    "network-evidence.mjs",
    "managed-origin-tabs.mjs",
    "managed-origin-worker.mjs",
    "pinned-session-ops.mjs",
    "task-tab-pool.mjs",
    "secondary-session-ops.mjs",
    "native-action.mjs",
    "file-upload.mjs",
    "screenshot_queue.mjs",
    "evidence_capture.mjs",
    "chrome-download-policy.mjs",
    "mcp-session-pump.mjs",
    "page_handoff.mjs",
    "mcp-native-upload-bridge.mjs",
    "mcp-native-upload-helper.mjs",
    "runner_core/entry_guard_page.js",
    "runner_core/native_label.js",
    "background-popup.mjs",
    "named-preview.mjs",
)
FILES = NODE_EXECUTION_FILES + (
    "engine.py",
    "run.py",
    "launch_queue.py",
    "evidence.py",
    "batch_ledger.py",
    "action_plans.py",
    "execution_report.py",
    "bug_drafts.py",
    "frontend_gate.py",
    "task_queue.py",
    "ARCHITECTURE.md",
    "ACTION-STANDARD.md",
    "action-contract.example.json",
    "CASE-EVIDENCE.md",
    "prepare_inputs.py",
    "INPUT-PREPARATION.md",
)


def runtime_diagnostic_hashes(project_id):
    """记录实际公共核心与所选产品代码，避免日志混用不同产品的来源。"""
    from .projects import load_project

    load_project(project_id)
    names = {"engine.py", "run.py", "runner_core/engine.py", "runner_core/browser.py"}
    names.update(NODE_EXECUTION_FILES)
    product_root = ROOT / "products" / project_id
    names.update(
        str(path.relative_to(ROOT))
        for path in product_root.rglob("*")
        if path.is_file() and path.suffix in {".py", ".js", ".mjs", ".json"}
    )
    return {name: file_hash(ROOT / name) for name in sorted(names)}


def file_hash(path):
    """对文件原始字节计算摘要，固定运行版本的实际内容。"""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _freeze_sources(project_id):
    """枚举同一产品实际运行源，发布前再次枚举以检测新增或删除。"""
    sources = set(FILES)
    sources.add("products/__init__.py")
    for directory in ("runner_core", "products/" + project_id, "projects/" + project_id):
        sources.update(
            p.relative_to(ROOT).as_posix()
            for p in (ROOT / directory).rglob("*")
            if p.is_file()
            and p.suffix in {".py", ".js", ".mjs", ".json"}
            and "__pycache__" not in p.parts
        )
    return sources


def _source_fingerprint(name):
    """内容及文件身份都须在一次读回期间稳定，不把混写内容当作快照。"""
    path = ROOT / name

    def identity(stat):
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    try:
        before = identity(path.stat())
        fingerprint = file_hash(path)
        after = identity(path.stat())
    except OSError as error:
        raise Blocked("FREEZE_SOURCE_CHANGED: " + name) from error
    if before != after:
        raise Blocked("FREEZE_SOURCE_CHANGED: " + name)
    return fingerprint, after


def _compile_frozen_python(path, sources):
    """仅编译冻结副本的 Python 字节，不执行模块、不生成 pyc 或暴露源码。"""
    for name in sorted(sources):
        if not name.endswith(".py"):
            continue
        try:
            compile((path / name).read_bytes(), name, "exec", dont_inherit=True)
        except SyntaxError as error:
            raise Blocked(f"FROZEN_PYTHON_SYNTAX_ERROR: {name}:{error.lineno}") from None


def freeze_release(destination, registry):
    """冻结稳定源快照并验证副本语法，通过后才写 manifest 原子发布。

    源在复制期间变化时明确拒绝，由调用者决定重试；不修改已发布的历史版本。
    """
    from .action_composition import validate_catalog

    registry = copy.deepcopy(registry)
    validate_catalog(registry)
    destination = Path(destination)
    if destination.exists():
        manifest = verify_release(destination)
        if json.loads((destination / "actions.json").read_text()) != registry:
            raise Blocked("ACTION_VERSION_ALREADY_EXISTS")
        _compile_frozen_python(destination, manifest["files"])
        return destination
    project_id = registry.get("project_id", "example")
    from .projects import load_project

    project = load_project(project_id)  # do not publish an unregistered product
    sources = _freeze_sources(project_id)
    before = {name: _source_fingerprint(name) for name in sorted(sources)}
    temporary = destination.with_name(destination.name + ".building")
    temporary.mkdir(parents=True, exist_ok=False)
    try:
        for name in sorted(sources):
            target = temporary / name
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copyfile(ROOT / name, target)
            except OSError as error:
                raise Blocked("FREEZE_SOURCE_CHANGED: " + name) from error
            if file_hash(target) != before[name][0]:
                raise Blocked("FREEZE_SOURCE_CHANGED: " + name)
            if name.endswith("/project.json"):
                config = json.loads(target.read_text())
                if registry.get("project_workspace"):
                    config["workspace"] = registry["project_workspace"]
                if project.config.get("jev_runtime"):
                    config["jev_runtime"] = project.config["jev_runtime"]
                atomic_json(target, config)
        atomic_json(temporary / "actions.json", registry)
        _compile_frozen_python(temporary, sources)
        if sources != _freeze_sources(project_id):
            raise Blocked("FREEZE_SOURCE_CHANGED: file_set")
        for name in sorted(sources):
            if _source_fingerprint(name) != before[name]:
                raise Blocked("FREEZE_SOURCE_CHANGED: " + name)
        atomic_json(
            temporary / "manifest.json",
            {
                "version": registry["version"],
                "capabilities": ["workbench_step_screenshots"],
                "files": {
                    name: file_hash(temporary / name) for name in (*sorted(sources), "actions.json")
                },
            },
        )
        temporary.rename(destination)
    except BaseException:
        # 只清理本调用独占创建的未发布目录，历史冻结包和首败证据不动。
        shutil.rmtree(temporary)
        raise
    return destination


def verify_release(path):
    """核对发布清单的每个文件及相对路径，拒绝被修改或越界的运行版本。"""
    path = Path(path)
    manifest = json.loads((path / "manifest.json").read_text())
    for name, expected in manifest["files"].items():
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts or file_hash(path / name) != expected:
            raise Blocked("PINNED_RUNTIME_CHANGED: " + name)
    return manifest


def bind(value, inputs):
    """递归替换显式 $input 引用，缺少数据立即停止，返回独立副本。"""
    if isinstance(value, dict):
        if set(value) == {"$input"}:
            if value["$input"] not in inputs:
                raise Blocked("DATA_GAP: " + value["$input"])
            return copy.deepcopy(inputs[value["$input"]])
        return {key: bind(item, inputs) for key, item in value.items()}
    if isinstance(value, list):
        return [bind(item, inputs) for item in value]
    return value


def wait_policy(spec):
    """读取并校验计划等待策略，避免无依据修改超时或事件等待行为。"""
    if "wait_policy" not in spec:
        return None
    policy = spec["wait_policy"]
    if (
        not isinstance(policy, dict)
        or set(policy) - {"kind", "max_wait_ms", "fast_polls"}
        or policy.get("kind") not in {"page_events", "poll"}
        or type(policy.get("max_wait_ms")) is not int
        or not 100 <= policy["max_wait_ms"] <= 1000
        or (
            "fast_polls" in policy
            and (type(policy["fast_polls"]) is not int or not 0 <= policy["fast_polls"] <= 20)
        )
    ):
        raise Blocked("INVALID_WAIT_POLICY")
    return copy.deepcopy(policy)


def compile_plan(spec, release):
    """从指定发布版本展开 Action、绑定本批输入并校验完整执行计划。"""
    from .execution_policy import normalize_execution_policy
    from .validation import validate

    execution_policy = normalize_execution_policy(spec.get("execution_policy"))

    manifest = verify_release(release)
    registry = json.loads((Path(release) / "actions.json").read_text())
    collection_policy = registry.get("session_collection_policy", {})
    if not isinstance(collection_policy, dict):
        raise Blocked("INVALID_REGISTRY_EXECUTION_POLICY")
    required_policy = normalize_execution_policy(collection_policy.get("execution_policy"))
    if required_policy is not None:
        # 当前冻结版本的禁止边界只能加严。计划遗漏或缩小类别不能绕过本批约束。
        execution_policy = {
            "version": 1,
            "forbidden_effects": sorted(
                set(required_policy["forbidden_effects"])
                | set((execution_policy or {}).get("forbidden_effects", []))
            ),
        }
    from .input_preparation import materialize_spec, verify_consumers
    from .projects import load_project

    preparing_project = load_project(registry.get("project_id", "example"))
    spec = materialize_spec(
        spec,
        project=preparing_project,
        force=registry.get("input_preparation_contract_version") == 1,
    )
    waiting = wait_policy(spec)
    if spec.get("status") != "ready" or spec.get("action_version") != registry["version"]:
        raise Blocked("PLAN_NOT_READY_OR_VERSION_MISMATCH")
    inputs = copy.deepcopy(spec.get("inputs", {}))
    platform = inputs.get("platform")
    from .action_composition import (
        expand_calls,
        validate_route_requirements,
        validate_selection,
    )

    calls, groups, aliases = expand_calls(spec.get("actions", []), registry, inputs)
    steps = []
    for item in calls:
        definition = registry["actions"].get(item.get("action"))
        if (
            not definition
            or definition.get("enabled", True) is not True
            or platform not in definition["variants"]
        ):
            raise Blocked("UNKNOWN_ACTION_OR_PLATFORM")
        overrides = item.get("_input_overrides", {})
        original_variant = definition["variants"][platform]
        step = bind(original_variant, {**inputs, **overrides})
        step["action_variant_sha256"] = digest(original_variant)
        step["id"] = item["id"]
        step["action_ref"] = item["action"]
        if overrides:
            step["input_overrides"] = overrides
        if item.get("_group_id"):
            step["action_group"] = item["_group_id"]
        # No free-form override of a submit guard or locator. Alternate negative
        # checks use their own Action rather than inheriting positive defaults.
        if item.get("arguments"):
            if item["action"] != "inspect.conditions":
                raise Blocked("UNAPPROVED_ACTION_OVERRIDE")
            if set(item["arguments"]) != {"assertions"}:
                raise Blocked("UNKNOWN_ACTION_ARGUMENTS")
            step["assertions"] = copy.deepcopy(item["arguments"]["assertions"])
        rule = item.get("selection")
        if rule is not None:
            validate_selection(rule)
            if not step.get("selection_required"):
                raise Blocked("UNAPPROVED_ACTION_SELECTION")
        if step.get("selection_required"):
            if not rule or not rule.get("source"):
                raise Blocked("DATA_GAP: ACTION_SELECTION_RULE")
            step.pop("order", None)
            step["allow_jev"] = False
            kind = rule.get("kind")
            if kind == "order" and rule.get("order") == "first":
                step["order"] = "first"
            elif kind == "exact" and rule.get("name"):
                step["target"]["name"] = rule["name"]
            elif kind == "semantic" and rule.get("criteria"):
                step["allow_jev"] = True
                step["description"] = rule["criteria"]
                if rule.get("fallback") == "first_current_eligible":
                    step["selection_fallback"] = rule["fallback"]
                    step["max_jev_attempts"] = 1
            else:
                raise Blocked("DATA_GAP: ACTION_SELECTION_RULE")
            step["selection_rule"] = rule
        if item.get("expectation_ids"):
            step["expectation_ids"] = item["expectation_ids"]
        steps.append(step)
    if registry.get("variant_metadata_version") == 1:
        validate_route_requirements(
            steps,
            registry,
            inputs,
            identity=spec.get("initial_identity"),
            bindings=spec.get("initial_bindings"),
            groups=groups,
        )
    from .projects import load_project

    project_id = registry.get("project_id", "example")
    if spec.get("project_id", project_id) != project_id:
        raise Blocked("PLAN_PROJECT_MISMATCH")
    project = load_project(project_id)
    verify_consumers(spec, steps, groups, registry)
    project.adapter.validate_inputs(inputs, steps)
    plan = {
        "project_id": project_id,
        "environment": spec["environment"],
        "start_url": spec["start_url"],
        "inputs": inputs,
        "steps": steps,
        "poll_ms": 200,
        "jev_project": spec["jev_project"],
        "action_pin": {
            "version": registry["version"],
            "registry_hash": digest(registry),
            "release_manifest_hash": digest(manifest),
        },
        "case_ids": spec.get("case_ids", []),
        "target_kind": spec.get("target_kind", "object"),
        "case_expectations": [
            {
                **expected,
                "step_id": aliases.get(expected["step_id"], expected["step_id"]),
            }
            for expected in copy.deepcopy(spec.get("case_expectations", []))
        ],
        "action_groups": groups,
        "execution_lock_dir": registry.get("shared_lock_directory", str(ROOT / "locks")),
        "version_evidence": spec.get("version_evidence"),
        "initial_identity": spec.get("initial_identity"),
        "initial_bindings": spec.get("initial_bindings", {}),
        "layout_recovery": copy.deepcopy(spec.get("layout_recovery", {})),
        "frontend_readiness_file": registry.get("frontend_readiness_file"),
        "bug_draft_directory": registry.get("bug_draft_directory"),
    }
    if spec.get("managed_origin_tab") is not None:
        # 租约 ID 是稳定任务身份；允许域策略来自 worker 启动配置，不能由计划授予。
        import re
        value = spec["managed_origin_tab"]
        if (not isinstance(value, dict) or set(value) != {"task_id", "lease_id"}
                or any(not isinstance(v, str) or not re.fullmatch(r"[\w.-]{1,160}", v)
                       for v in value.values())):
            raise Blocked("MANAGED_TAB_PLAN_INVALID")
        plan["managed_origin_tab"] = copy.deepcopy(value)
    from .qualification import qualification_payloads

    # 只从已verify_release的冻结文件摘要计算，spec中的同名声明不能替代真实来源。
    plan["frontend_qualification_sources"] = qualification_payloads(manifest, project_id)[
        "qualification_sources"
    ]
    if spec.get("frontend_readiness_file") is not None:
        external_gate = spec["frontend_readiness_file"]
        if not isinstance(external_gate, str) or not external_gate.strip():
            raise Blocked("INVALID_EXTERNAL_FRONTEND_READINESS_FILE")
        plan["frontend_readiness_file"] = external_gate
    if spec.get("baseline_binding") is not None:
        plan["baseline_binding"] = copy.deepcopy(spec["baseline_binding"])
    if execution_policy is not None:
        # 保留使用者本批禁执行边界；展开后的每个叶子再由公共validate独立核风险。
        plan["execution_policy"] = execution_policy
    from .evidence import WORKBENCH_SCREENSHOTS, validate_evidence_policy

    evidence_policy = spec.get("evidence_policy")
    supports_workbench = "workbench_step_screenshots" in manifest.get("capabilities", [])
    if evidence_policy is None and supports_workbench:
        evidence_policy = WORKBENCH_SCREENSHOTS
    if evidence_policy is not None:
        normalized = validate_evidence_policy(evidence_policy)
        if normalized["screenshots"] == "workbench" and not supports_workbench:
            raise Blocked("PINNED_RUNTIME_STEP_SCREENSHOTS_UNSUPPORTED")
        plan["evidence_policy"] = copy.deepcopy(evidence_policy)
    if spec.get("navigation_policy"):
        if not isinstance(spec["navigation_policy"], dict):
            raise Blocked("INVALID_NAVIGATION_POLICY")
        plan["navigation_policy"] = copy.deepcopy(spec["navigation_policy"])
    from .entry_guard import compile_entry_guard

    entry_guard = compile_entry_guard(spec, preparing_project)
    if entry_guard is not None:
        plan["entry_guard"] = entry_guard
    browser_policy = preparing_project.config.get("browser_policy")
    if browser_policy is not None:
        plan["browser_policy"] = copy.deepcopy(browser_policy)
    if spec.get("prepared_input_snapshot") is not None:
        plan["input_preparation"] = copy.deepcopy(spec["prepared_input_snapshot"])
    if plan["frontend_readiness_file"] is None:
        plan.pop("frontend_readiness_file")
    if not plan["layout_recovery"]:
        plan.pop("layout_recovery")  # Preserve old pinned-plan repair semantics.
    if waiting is not None:
        plan["wait_policy"] = waiting
    auxiliary = spec.get("auxiliary_review")
    if auxiliary is not None:
        if (
            not isinstance(auxiliary, dict)
            or set(auxiliary) != {"kind", "timeout_s"}
            or auxiliary.get("kind") != "manuscript_consistency"
            or type(auxiliary.get("timeout_s")) is not int
            or not 5 <= auxiliary["timeout_s"] <= 120
        ):
            raise Blocked("INVALID_AUXILIARY_REVIEW_POLICY")
        plan["auxiliary_review"] = copy.deepcopy(auxiliary)
    from .frontend_gate import require_ready

    require_ready(plan, readiness_base=project.workspace, workspace_root=project.workspace)
    from .case_catalog import bind_catalog, verify_catalog

    plan["case_catalog"] = spec.get("case_catalog")
    plan["case_requirements"] = bind_catalog(plan["case_catalog"], plan["case_ids"])
    verify_catalog(plan)
    if not project.accepts_url(plan["start_url"]):
        raise Blocked("PROJECT_ENVIRONMENT_MISMATCH")
    validate(plan)
    if registry.get("variant_metadata_version") == 1:
        from .action_composition import route_check_summary

        plan["route_check"] = route_check_summary(plan)
    return plan
