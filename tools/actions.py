"""按需查询真实 Action，避免 Agent 把整份注册表送入上下文。

查询读取维护源码或显式固定版本；中文用途与功能组来自产品索引。
prepare 默认临时编译检查，仅显式指定 output 才保存本批计划；不连接浏览器或发布版本。
"""

import argparse
import difflib
import hashlib
import importlib
import json
import re
import sys
from pathlib import Path

# 本工具之后才导入Runner模块，禁止这些本地源码生成__pycache__。
sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "execution-runtime"
PRODUCT_REGISTRY = ROOT / "action-library/products.json"
# JSON只指向已审核的builder，不允许索引内容导入任意模块。新增产品同时注册两处。
TRUSTED_BUILDERS = {"example": "products.example.actions:build"}
# Site adapters may register optional specialized preparation and readiness modules.
PLANNING_MODULES = {"example": "products.example.planning"}
MAX_ITEMS = 30
MAX_DEPTH = 8
MAX_OUTPUT_BYTES = 128 * 1024
PRODUCT_PATTERN = re.compile(r"[a-z][a-z0-9_-]{0,63}")


class DiscoveryError(ValueError):
    """只读查询无法完成，携带可供调用者展示的有界结构化原因。"""

    def __init__(self, code, **details):
        self.code, self.details = code, details
        super().__init__(code)


def content_hash(value):
    """计算规范JSON指纹；来源不同也明确给出哈希所对应的内容。"""
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def registered_products():
    """读取显式产品目录，并核对受信builder、平台声明及每产品独立索引路径。"""
    document = json.loads(PRODUCT_REGISTRY.read_text(encoding="utf-8"))
    entries = document.get("products")
    if document.get("schema") != 1 or not isinstance(entries, dict) or not entries:
        raise DiscoveryError("INVALID_PRODUCT_DIRECTORY")
    # 暂不发布的产品仅登记在本机覆盖目录，不能改写共享目录或覆盖已交付产品。
    local_directory = PRODUCT_REGISTRY.parent.parent / "local/products.json"
    if local_directory.is_file():
        local = json.loads(local_directory.read_text(encoding="utf-8"))
        extra = local.get("products")
        if local.get("schema") != 1 or not isinstance(extra, dict):
            raise DiscoveryError("INVALID_LOCAL_PRODUCT_DIRECTORY")
        if set(extra) & set(entries):
            raise DiscoveryError("LOCAL_PRODUCT_OVERRIDE_FORBIDDEN")
        entries = {**entries, **extra}
    result = {}
    library = PRODUCT_REGISTRY.parent.resolve()
    for product_id, entry in entries.items():
        if not isinstance(product_id, str) or not PRODUCT_PATTERN.fullmatch(product_id):
            raise DiscoveryError("INVALID_PRODUCT_ID")
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            raise DiscoveryError("INVALID_PRODUCT_METADATA", product_id=product_id)
        trusted = TRUSTED_BUILDERS.get(product_id)
        if trusted is None or entry.get("builder") != trusted:
            raise DiscoveryError("UNTRUSTED_PRODUCT_BUILDER", product_id=product_id)
        choices = entry.get("platforms")
        if (
            not isinstance(choices, list)
            or not choices
            or any(not isinstance(value, str) or not value.strip() for value in choices)
            or len(set(choices)) != len(choices)
        ):
            raise DiscoveryError("INVALID_PRODUCT_PLATFORMS", product_id=product_id)
        relative = Path(entry.get("index", ""))
        boundary = (library / "products" / product_id).resolve()
        index_path = (library / relative).resolve()
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or not boundary.is_relative_to(library)
            or not index_path.is_relative_to(boundary)
        ):
            raise DiscoveryError("PRODUCT_INDEX_OUTSIDE_PRODUCT", product_id=product_id)
        result[product_id] = {**entry, "id": product_id, "index_path": index_path}
    return result


def product_metadata(product="example"):
    """产品由用户显式选择；未知ID绝不回退到其他产品。"""
    if not isinstance(product, str) or not PRODUCT_PATTERN.fullmatch(product):
        raise DiscoveryError("INVALID_PRODUCT_ID")
    entries = registered_products()
    if product not in entries:
        raise DiscoveryError(
            "UNKNOWN_PRODUCT", product_id=product, available_products=list(entries)
        )
    return entries[product]


def product_navigation(product="example"):
    """加载单产品功能目录；组Markdown只能位于本产品目录内。"""
    metadata = product_metadata(product)
    index_path = metadata["index_path"]
    document = json.loads(index_path.read_text(encoding="utf-8"))
    groups = document.get("groups")
    if document.get("schema") != 1 or document.get("product_id") != product:
        raise DiscoveryError("PRODUCT_INDEX_ID_MISMATCH", product_id=product)
    if not isinstance(groups, list) or not groups:
        raise DiscoveryError("INVALID_PRODUCT_GROUPS", product_id=product)
    seen = set()
    checked = []
    for group in groups:
        if not isinstance(group, dict):
            raise DiscoveryError("INVALID_PRODUCT_GROUPS", product_id=product)
        group_id, name = group.get("id"), group.get("name")
        if (
            not isinstance(group_id, str)
            or not PRODUCT_PATTERN.fullmatch(group_id)
            or group_id in seen
            or not isinstance(name, str)
            or not name.strip()
        ):
            raise DiscoveryError("INVALID_PRODUCT_GROUPS", product_id=product)
        relative = Path(group.get("path", ""))
        location = (index_path.parent / relative).resolve()
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or not location.is_relative_to(index_path.parent.resolve())
            or location.suffix != ".md"
        ):
            raise DiscoveryError("GROUP_INDEX_OUTSIDE_PRODUCT", product_id=product, group=group_id)
        seen.add(group_id)
        checked.append({**group, "file": location})
    return metadata, checked


def _index_rows(text, *, group=None, group_names=None):
    """只提取人工阅读表的名称，不把索引当执行定义；显式旧Markdown仍可读取。"""
    labels = {}
    current = group
    for line in text.splitlines():
        heading = re.fullmatch(r"## \d+\. (.+)（\d+项）", line)
        if heading and group_names:
            current = group_names.get(heading.group(1))
        row = re.match(r"\| `([^`]+)` \| ([^|]+) \|", line)
        if row:
            action_id, name = row.groups()
            if action_id in labels:
                raise DiscoveryError("DUPLICATE_ACTION_INDEX_ID", action_id=action_id)
            labels[action_id] = {"name": name.strip(), "group": current}
    return labels


def read_index(path=None, *, product="example"):
    """默认读取示例产品独立分组索引；指定产品时只读对应产品，不扫描其他目录。"""
    _, groups = product_navigation(product)
    if path is not None:
        selected = next((group for group in groups if group["file"] == Path(path).resolve()), None)
        if selected is None:
            raise DiscoveryError("INDEX_FILE_NOT_IN_SELECTED_PRODUCT", product_id=product)
        groups = [selected]
    labels = {}
    for group in groups:
        text = group["file"].read_text(encoding="utf-8")
        if f"产品：`{product}`" not in text or f"功能组：`{group['id']}`" not in text:
            raise DiscoveryError("GROUP_INDEX_ID_MISMATCH", product_id=product, group=group["id"])
        additions = _index_rows(text, group=group["id"])
        duplicated = labels.keys() & additions.keys()
        if duplicated:
            raise DiscoveryError("DUPLICATE_ACTION_INDEX_ID", action_id=sorted(duplicated)[0])
        labels.update(additions)
    return labels


def readable_index_metadata(product="example"):
    """指纹覆盖目录与11组等实际已读短索引，不再只哈希已缩短的旧入口。"""
    metadata, groups = product_navigation(product)
    files = [metadata["index_path"], *(group["file"] for group in groups)]
    hashes = {
        str(path.relative_to(PRODUCT_REGISTRY.parent)): hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
        for path in files
    }
    return {
        "path": str(metadata["index_path"]),
        "sha256": content_hash(hashes),
        "hash_basis": "product index and group Markdown file hashes",
        "file_count": len(hashes),
        "note": "只读所选产品的中文索引；执行契约来自明确源码或冻结版本",
    }


def _validate_product_catalog(registry, product, metadata):
    """核对整库和每个动作所属产品；冻结目录也必须明确声明来源。"""
    declared = registry.get("project_id", registry.get("product_id"))
    if declared is None:
        raise DiscoveryError("ACTION_REGISTRY_PRODUCT_MISSING", product_id=product)
    for field in ("project_id", "product_id"):
        if field in registry and registry[field] != product:
            raise DiscoveryError(
                "ACTION_CATALOG_PRODUCT_MISMATCH",
                product_id=product,
                declared_product=registry[field],
            )
    actions = registry.get("actions")
    if not isinstance(actions, dict) or any(
        not isinstance(value, dict) or key != value.get("id") for key, value in actions.items()
    ):
        raise DiscoveryError("INVALID_ACTION_REGISTRY")
    for action_id, definition in actions.items():
        declared_action = definition.get("project_id")
        if declared_action != product:
            raise DiscoveryError("ACTION_PRODUCT_MISMATCH", product_id=product, action_id=action_id)
        if any(platform not in metadata["platforms"] for platform in platforms(definition)):
            raise DiscoveryError(
                "ACTION_REGISTRY_PLATFORM_MISMATCH", product_id=product, action_id=action_id
            )


def load_catalog(*, release=None, source=False, product="example"):
    """从所选产品受信builder或同产品冻结包读取；不猜发布版本、不回退到其他产品。"""
    if source and release:
        raise DiscoveryError("SOURCE_AND_RELEASE_ARE_EXCLUSIVE")
    product_info = product_metadata(product)
    if str(RUNTIME) not in sys.path:
        sys.path.insert(0, str(RUNTIME))
    if release:
        from runner_core.action_plans import verify_release

        root = Path(release).expanduser().resolve()
        try:
            manifest = verify_release(root)
            raw = (root / "actions.json").read_bytes()
            registry = json.loads(raw)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
            raise DiscoveryError(
                "RELEASE_VERIFICATION_FAILED", error_type=type(error).__name__
            ) from error
        if "actions.json" not in manifest.get("files", {}):
            raise DiscoveryError("RELEASE_ACTIONS_NOT_PINNED")
        if not isinstance(registry.get("version"), str) or not registry["version"]:
            raise DiscoveryError("RELEASE_VERSION_MISSING")
        if registry.get("version") != manifest.get("version"):
            raise DiscoveryError("RELEASE_VERSION_MISMATCH")
        metadata = {
            "kind": "frozen_release",
            "path": str(root),
            "version": registry.get("version"),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "hash_basis": "actions.json bytes",
            "manifest_sha256": content_hash(manifest),
        }
    else:
        module_name, function_name = product_info["builder"].split(":", 1)
        build = getattr(importlib.import_module(module_name), function_name)
        if not callable(build):
            raise DiscoveryError("INVALID_PRODUCT_BUILDER", product_id=product)
        registry = build("maintenance-source")
        metadata = {
            "kind": "maintenance_source",
            "path": str(RUNTIME / Path(*module_name.split(".")).parent),
            "version": registry.get("version"),
            "sha256": content_hash(registry),
            "hash_basis": "canonical built registry JSON",
            "note": "维护源码查询；未发布，不代表当前页面已验证",
        }
    _validate_product_catalog(registry, product, product_info)
    metadata["product_id"] = product
    metadata["product_name"] = product_info["name"]
    return registry, metadata


def platforms(definition):
    """按原子分支或组合成员返回实际平台，不推断尚未实现模式。"""
    field = "members" if definition.get("kind", "atomic") == "composite" else "variants"
    return list(definition.get(field, {}))


def summary(action_id, definition, labels):
    """返回短目录条目，缺中文索引时原样保留ID，不让模型猜业务含义。"""
    label = labels.get(action_id, {})
    return {
        "id": action_id,
        "name": label.get("name") or action_id,
        "group": label.get("group"),
        "kind": definition.get("kind", "atomic"),
        "platforms": platforms(definition),
        "enabled": definition.get("enabled", True),
        "indexed": action_id in labels,
    }


def group_summaries(actions, labels, *, product="example"):
    """只返回所选产品的功能组摘要，不附带所有Action条目。"""
    _, navigation = product_navigation(product)
    groups = []
    for item in navigation:
        count = sum(labels.get(key, {}).get("group") == item["id"] for key in actions)
        groups.append(
            {
                "id": item["id"],
                "name": item["name"],
                "count": count,
                "index_path": str(item["file"]),
            }
        )
    return {"groups": groups, "unindexed_count": sum(key not in labels for key in actions)}


def list_actions(
    actions, labels, *, group=None, platform=None, query="", limit=10, offset=0, product="example"
):
    """按组/平台/字面词筛选并分页；候选不足不回退全库。"""
    if not 1 <= limit <= MAX_ITEMS or offset < 0:
        raise DiscoveryError("INVALID_PAGE_BOUND", max_limit=MAX_ITEMS)
    product_info, groups = product_navigation(product)
    allowed_groups = [item["id"] for item in groups]
    if group is not None and group not in allowed_groups:
        raise DiscoveryError(
            "UNKNOWN_ACTION_GROUP", product_id=product, allowed_groups=allowed_groups
        )
    validate_platform(platform, product_info)
    if len(query) > 200:
        raise DiscoveryError("QUERY_TOO_LONG", max_characters=200)
    items = []
    needle = query.casefold()
    for action_id, definition in actions.items():
        item = summary(action_id, definition, labels)
        if group is not None and item["group"] != group:
            continue
        if platform is not None and platform not in item["platforms"]:
            continue
        if needle and needle not in (item["id"] + " " + item["name"]).casefold():
            continue
        items.append(item)
    return {
        "total": len(items),
        "limit": limit,
        "offset": offset,
        "items": items[offset : offset + limit],
        "next_offset": offset + limit if offset + limit < len(items) else None,
    }


def action_details(action_id, actions, labels, *, platform=None, expand=False):
    """查询一项完整定义；组合依赖仅在显式展开时有界读取，循环明确拒绝。"""
    if len(action_id) > 200:
        raise DiscoveryError("ACTION_ID_TOO_LONG", max_characters=200)
    if action_id not in actions:
        suggestions = difflib.get_close_matches(action_id, list(actions), n=5, cutoff=0.5)
        raise DiscoveryError("UNKNOWN_ACTION_ID", action_id=action_id, suggestions=suggestions)
    definition = actions[action_id]
    available = platforms(definition)
    if platform is not None and platform not in available:
        raise DiscoveryError(
            "ACTION_PLATFORM_NOT_SUPPORTED", action_id=action_id, platforms=available
        )
    selected = [platform] if platform else available
    composite = definition.get("kind", "atomic") == "composite"
    contracts = {}
    for name in selected:
        if composite:
            contracts[name] = {
                "parameter_schema": definition.get("parameter_schema", {}).get(name),
                "selection_parameters": definition.get("selection_parameters", []),
                "members": definition.get("members", {}).get(name, []),
                "preconditions": definition.get("preconditions"),
                "success_conditions": definition.get("success_conditions"),
                "effects": definition.get("effects"),
            }
        else:
            variant = definition.get("variants", {}).get(name, {})
            contracts[name] = {
                "input_parameters": definition.get("input_parameters", {}).get(name, []),
                "parameter_schema": definition.get("parameter_schema", {}).get(name),
                "input": variant.get("input"),
                "required_inputs": variant.get("required_inputs", []),
                "selection_required": variant.get("selection_required", False),
                "allowed_selection_rules": definition.get("allowed_selection_rules", []),
                "guard": variant.get("guard"),
                "after": variant.get("after"),
                "operation": variant.get("op"),
                "region": variant.get("region"),
                "effects": definition.get("effects"),
                "variant": variant,
            }
    result = {
        **summary(action_id, definition, labels),
        "selected_platforms": selected,
        "contracts": contracts,
        "definition": discovery_definition(definition),
        "definition_sha256": content_hash(definition),
    }
    if expand:
        dependencies = []
        seen = {action_id}
        visited = set()

        def visit(current, current_platform, lineage):
            if current in lineage:
                raise DiscoveryError("ACTION_DEPENDENCY_CYCLE", cycle=[*lineage, current])
            if len(lineage) >= MAX_DEPTH:
                raise DiscoveryError("ACTION_DEPENDENCY_DEPTH_LIMIT", max_depth=MAX_DEPTH)
            if (current, current_platform) in visited:
                return
            visited.add((current, current_platform))
            current_definition = actions.get(current)
            if current_definition is None:
                raise DiscoveryError("UNKNOWN_ACTION_DEPENDENCY", action_id=current)
            if current_platform not in platforms(current_definition):
                raise DiscoveryError("DEPENDENCY_PLATFORM_MISMATCH", action_id=current)
            if current not in seen:
                if len(dependencies) >= MAX_ITEMS:
                    raise DiscoveryError(
                        "ACTION_DEPENDENCY_COUNT_LIMIT", max_dependencies=MAX_ITEMS
                    )
                seen.add(current)
                dependencies.append(
                    {
                        **summary(current, current_definition, labels),
                        "definition": discovery_definition(current_definition),
                        "definition_sha256": content_hash(current_definition),
                    }
                )
            if current_definition.get("kind", "atomic") == "composite":
                for member in current_definition.get("members", {}).get(current_platform, []):
                    visit(member["action"], current_platform, [*lineage, current])

        for selected_platform in selected:
            visit(action_id, selected_platform, [])
        result["dependencies"] = dependencies
    return result


def discovery_definition(definition):
    """限制查询中的大观察清单；原定义及其指纹仍在产品注册表。"""
    result = dict(definition)
    omitted = {}
    for field in ("parameter_observations", "locator_observations"):
        value = result.get(field)
        if isinstance(value, list) and len(json.dumps(value, ensure_ascii=False).encode()) > 16384:
            omitted[field] = {"count": len(value), "sha256": content_hash(value)}
            result.pop(field)
    if omitted:
        result["discovery_omitted_observations"] = {
            "fields": omitted,
            "source": "完整观察清单保留在本产品来源注册表；定义指纹对应完整原定义。",
        }
    return result


def bounded_json(value):
    """限制最终响应体积；超限返回诊断，绝不截断完整定义伪装成功。"""
    text = json.dumps(value, ensure_ascii=False, indent=2)
    size = len(text.encode())
    if size > MAX_OUTPUT_BYTES:
        raise DiscoveryError(
            "ACTION_OUTPUT_TOO_LARGE", max_bytes=MAX_OUTPUT_BYTES, actual_bytes=size
        )
    return text


def validate_platform(platform, metadata):
    """平台来自所选产品元信息，每个产品独立声明支持的范围。"""
    if platform is not None and platform not in metadata["platforms"]:
        raise DiscoveryError(
            "UNKNOWN_PRODUCT_PLATFORM",
            product_id=metadata["id"],
            allowed_platforms=metadata["platforms"],
        )


def add_origin_arguments(parser, *, nested=False):
    """来源与产品选项可在子命令前后；多个不同产品选择拒绝而非悄悄覆盖。"""
    origins = parser.add_mutually_exclusive_group()
    origins.add_argument("--source", action="store_true", default=argparse.SUPPRESS)
    origins.add_argument("--release", type=Path, default=argparse.SUPPRESS)
    parser.add_argument(
        "--product",
        action="append",
        dest="product_after" if nested else "product_before",
        default=argparse.SUPPRESS,
    )


def parse_args(argv=None):
    """构建产品→功能组→Action的只读CLI，目录分页仍默认10项、最大30项。"""
    parser = argparse.ArgumentParser(description=__doc__)
    add_origin_arguments(parser)
    commands = parser.add_subparsers(dest="command", required=True)
    products = commands.add_parser("products", help="查看显式注册的产品目录")
    add_origin_arguments(products, nested=True)
    groups = commands.add_parser("groups", help="查看所选产品功能组摘要")
    add_origin_arguments(groups, nested=True)
    listing = commands.add_parser("list", help="筛选并分页查看单产品短Action目录")
    add_origin_arguments(listing, nested=True)
    listing.add_argument("--group")
    listing.add_argument("--platform")
    listing.add_argument("--query", default="")
    listing.add_argument("--limit", type=int, default=10)
    listing.add_argument("--offset", type=int, default=0)
    listing.add_argument("--ready-only", action="store_true", help="仅列可准备调用的安全动作")
    show = commands.add_parser(
        "show", help="查看Action契约；大型观察清单按哈希摘要，原数据在产品来源注册表"
    )
    add_origin_arguments(show, nested=True)
    show.add_argument("action_id")
    show.add_argument("--platform")
    show.add_argument("--expand", action="store_true", help="有界展开组合依赖")
    show.add_argument(
        "--compact",
        action="store_true",
        help="仅返回执行契约、摘要和完整定义哈希，省略重复的定义副本",
    )
    readiness = commands.add_parser("readiness", help="查看产品动作可准备状态及阻塞原因")
    add_origin_arguments(readiness, nested=True)
    readiness.add_argument("--group")
    prepare = commands.add_parser(
        "prepare", help="将产品动作调用编译为普通 Runner 计划；默认仅临时检查"
    )
    add_origin_arguments(prepare, nested=True)
    prepare.add_argument("--spec", type=Path, required=True)
    prepare.add_argument(
        "--output", type=Path, help="显式保存到一个新的本地目录；不发布或切换版本指针"
    )
    prepare.add_argument(
        "--allow-uploads", action="store_true", help="允许准备文件选择契约，实际执行仍需上传授权"
    )
    prepare.add_argument(
        "--allow-writes", action="store_true", help="准备既有白名单写契约；不授予实际写入权限"
    )
    prepare.add_argument(
        "--allow-real-messaging", action="store_true",
        help="显式准备已知真实消息风险的白名单更新；还需 --allow-writes 和实际执行授权",
    )
    prepare.add_argument(
        "--allow-billable", action="store_true",
        help="允许准备计费风险契约；仅适用支持该选项的产品，实际执行仍需授权",
    )
    args = parser.parse_args(argv)
    specified = getattr(args, "product_before", []) + getattr(args, "product_after", [])
    selected = list(dict.fromkeys(specified or ["example"]))
    if len(selected) != 1:
        raise DiscoveryError("CONFLICTING_PRODUCT_SELECTION")
    args.product = selected[0]
    return args


def main(argv=None):
    """按已选产品输出来源与有界JSON；未知产品/错产品冻结包明确拒绝。"""
    try:
        args = parse_args(argv)
        product_info = product_metadata(args.product)
        if args.command in {"readiness", "prepare"}:
            if args.product not in PLANNING_MODULES or getattr(args, "release", None):
                raise DiscoveryError("PRODUCT_SOURCE_PREPARATION_REQUIRED")
            sys.path.insert(0, str(RUNTIME))
            planning = importlib.import_module(PLANNING_MODULES[args.product])

            if args.command == "readiness":
                print(bounded_json({"status": "OK", **planning.readiness_summary(args.group)}))
                return 0
            import tempfile

            from runner_core.action_plans import compile_plan, freeze_release
            from runner_core.engine import Blocked, atomic_json

            try:
                options = {
                    "allow_uploads": args.allow_uploads,
                    "allow_writes": args.allow_writes,
                    "allow_real_messaging": args.allow_real_messaging,
                }
                if args.allow_billable:
                    if not getattr(planning, "SUPPORTS_BILLABLE_PREPARATION", False):
                        raise DiscoveryError("PRODUCT_BILLABLE_PREPARATION_UNSUPPORTED")
                    options["allow_billable"] = True
                spec, registry, blockers = planning.prepare_registry(
                    json.loads(args.spec.read_text()), **options
                )
            except ValueError as error:
                code = str(error)
                if re.fullmatch(r"[A-Z][A-Z0-9_]+", code):
                    raise DiscoveryError(code) from error
                raise
            if blockers:
                print(bounded_json({"status": "BLOCKED", "actions": blockers}))
                return 2
            if args.output and args.output.exists():
                raise DiscoveryError("PREPARATION_OUTPUT_ALREADY_EXISTS")
            try:
                with tempfile.TemporaryDirectory(prefix="runner-plan-check-") as temporary:
                    plan = compile_plan(spec, freeze_release(Path(temporary) / "release", registry))
                result = {
                    "status": "READY",
                    "steps": len(plan["steps"]),
                    "browser_connected": False,
                }
                if args.output:
                    release = freeze_release(args.output.resolve() / "release", registry)
                    plan = compile_plan(spec, release)
                    atomic_json(args.output / "spec.json", spec)
                    atomic_json(args.output / "plan.json", plan)
                    result["plan"] = str((args.output / "plan.json").resolve())
                    result["release"] = str(release)
                print(bounded_json(result))
                return 0
            except Blocked as error:
                print(bounded_json({"status": "BLOCKED", "code": str(error).split(":", 1)[0]}))
                return 2
        if args.command == "products":
            if getattr(args, "release", None):
                raise DiscoveryError("PRODUCT_DIRECTORY_HAS_NO_RELEASE")
            entries = registered_products()
            data = [
                {
                    "id": key,
                    "name": info["name"],
                    "platforms": info["platforms"],
                    "index": str(info["index_path"]),
                    "builder": info["builder"],
                }
                for key, info in entries.items()
            ]
            directory_source = {
                "path": str(PRODUCT_REGISTRY),
                "sha256": hashlib.sha256(PRODUCT_REGISTRY.read_bytes()).hexdigest(),
                "kind": "explicit_product_directory",
            }
            local_directory = PRODUCT_REGISTRY.parent.parent / "local/products.json"
            if local_directory.is_file():
                directory_source["local_overlay"] = {
                    "path": str(local_directory),
                    "sha256": hashlib.sha256(local_directory.read_bytes()).hexdigest(),
                }
            print(
                bounded_json(
                    {
                        "status": "OK",
                        "products": data,
                        "source": directory_source,
                    }
                )
            )
            return 0
        registry, metadata = load_catalog(
            release=getattr(args, "release", None),
            source=getattr(args, "source", False),
            product=args.product,
        )
        actions = registry["actions"]
        labels = read_index(product=args.product)
        metadata["readable_index"] = readable_index_metadata(args.product)
        if args.command == "groups":
            data = group_summaries(actions, labels, product=args.product)
        elif args.command == "list":
            if args.ready_only:
                module = PLANNING_MODULES.get(args.product)
                if not module:
                    raise DiscoveryError("PRODUCT_READINESS_FILTER_UNSUPPORTED")
                readiness = importlib.import_module(module).action_readiness(registry)
                actions = {
                    key: value for key, value in actions.items() if readiness[key] == "ready"
                }
            data = list_actions(
                actions,
                labels,
                product=args.product,
                group=args.group,
                platform=args.platform,
                query=args.query,
                limit=args.limit,
                offset=args.offset,
            )
        else:
            validate_platform(args.platform, product_info)
            data = action_details(
                args.action_id, actions, labels, platform=args.platform, expand=args.expand
            )
            if args.compact:
                data.pop("definition", None)
                data["definition_omitted"] = (
                    "完整定义保留在来源注册表；definition_sha256 对应原定义"
                )
        print(bounded_json({"status": "OK", "source": metadata, **data}))
        return 0
    except DiscoveryError as error:
        print(
            json.dumps({"status": "ERROR", "code": error.code, **error.details}, ensure_ascii=False)
        )
        return 2
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
        ImportError,
        AttributeError,
    ) as error:
        print(
            json.dumps(
                {
                    "status": "ERROR",
                    "code": "ACTION_QUERY_FAILED",
                    "error_type": type(error).__name__,
                },
                ensure_ascii=False,
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
