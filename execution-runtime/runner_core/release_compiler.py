"""从固定发布版本调用匹配的计划编译器，防止新旧编译规则混用。"""

import json
import sys
from pathlib import Path
from subprocess import PIPE, Popen, TimeoutExpired

from .action_plans import verify_release
from .engine import Blocked, digest

_WORKER = r"""
import json, sys
from pathlib import Path
root = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(root))
try:
    from runner_core.action_plans import compile_plan
    plan = compile_plan(json.load(sys.stdin), root)
    # -I starts a fresh interpreter. Also reject accidental product/core imports
    # from another checkout instead of quietly trusting a mixed-version plan.
    loaded = {}
    for name, module in tuple(sys.modules.items()):
        if name == 'runner_core' or name.startswith('runner_core.') or name == 'products' or name.startswith('products.'):
            path = getattr(module, '__file__', None)
            if path:
                loaded[name] = str(Path(path).resolve().relative_to(root))
    print(json.dumps({'ok': True, 'plan': plan, 'loaded': loaded}, ensure_ascii=False))
except Exception as error:
    print(json.dumps({'ok': False, 'error_type': type(error).__name__, 'reason': str(error)}, ensure_ascii=False))
"""


def compile_pinned_plan(spec, release):
    """在隔离的固定版本导入上下文中编译计划，避免套用当前维护源的新规则。"""
    root = Path(release).resolve()
    manifest = verify_release(root)
    required = {
        "runner_core/action_plans.py",
        "runner_core/validation.py",
        "runner_core/projects.py",
    }
    if not required <= manifest["files"].keys():
        raise Blocked("PINNED_COMPILER_NOT_IN_MANIFEST")
    registry = json.loads((root / "actions.json").read_text())
    with Popen(
        [sys.executable, "-I", "-B", "-c", _WORKER, str(root)],
        stdin=PIPE,
        stdout=PIPE,
        stderr=PIPE,
        text=True,
    ) as child:
        try:
            stdout, _stderr = child.communicate(json.dumps(spec, ensure_ascii=False), timeout=30)
        except TimeoutExpired:
            child.kill()
            child.communicate()
            raise Blocked("PINNED_COMPILER_TIMEOUT") from None
    # Compilation may read files outside the release (prepared input evidence),
    # but its own complete manifest must remain exactly the prechecked snapshot.
    if verify_release(root) != manifest:
        raise Blocked("PINNED_COMPILER_MANIFEST_CHANGED")
    if child.returncode:
        # Do not echo arbitrary stderr, which could contain plan inputs.
        raise Blocked("PINNED_COMPILER_PROCESS_FAILED")
    try:
        result = json.loads(stdout)
    except (ValueError, TypeError):
        raise Blocked("PINNED_COMPILER_INVALID_RESPONSE") from None
    if not result.get("ok"):
        reason = str(result.get("reason", "PINNED_COMPILER_FAILED"))
        if result.get("error_type") == "ValueError":
            raise ValueError(reason)
        raise Blocked(reason)
    loaded = result.get("loaded", {})
    if not {
        "runner_core.action_plans",
        "runner_core.validation",
        "runner_core.projects",
        "products." + registry.get("project_id", "example") + ".adapter",
    } <= loaded.keys() or any(path not in manifest["files"] for path in loaded.values()):
        raise Blocked("PINNED_COMPILER_IMPORT_UNVERIFIED")
    plan = result.get("plan", {})
    if plan.get("action_pin") != {
        "version": registry["version"],
        "registry_hash": digest(registry),
        "release_manifest_hash": digest(manifest),
    }:
        raise Blocked("PINNED_COMPILER_PLAN_PIN_CHANGED")
    return plan
