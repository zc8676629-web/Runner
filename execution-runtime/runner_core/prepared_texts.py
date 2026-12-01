"""保存项目隔离、不可变且有来源的预制测试文字。

引用按哈希解析，禁止临场编造缺失文字；本模块没有模型或浏览器调用。"""

import copy
import hashlib
import json
import math
import os
import re
import stat
import tempfile
from pathlib import Path

from .engine import Blocked

REFERENCE = "$prepared_text"
OVERLAYS = ("parameters", "overrides", "input_overrides", "_input_overrides")


class PreparedTextError(Blocked):
    """A missing, altered or incorrectly bound prepared input is never fabricated."""


def fail(reason):
    """抛出带稳定错误码的预制文本错误，交由计划准备阶段处理。"""
    raise PreparedTextError("PREPARED_TEXT_" + reason)


def validate_json(value, *, path=(), seen=None):
    """拒绝循环对象、过深嵌套及非有限数值，保证输入可以稳定持久化。"""
    if len(path) > 64:
        fail("NESTING_LIMIT")
    if value is None or type(value) in (str, bool, int):
        return
    if type(value) is float and math.isfinite(value):
        return
    if type(value) not in (dict, list):
        fail("INVALID_JSON")
    seen = set() if seen is None else seen
    if id(value) in seen:
        fail("CYCLIC_INPUT")
    seen.add(id(value))
    try:
        if isinstance(value, dict):
            if any(not isinstance(key, str) for key in value):
                fail("INVALID_JSON_KEY")
            children = value.items()
        else:
            children = enumerate(value)
        for key, item in children:
            validate_json(item, path=(*path, key), seen=seen)
    finally:
        seen.remove(id(value))


def canonical(value):
    """校验为有限 JSON 后生成稳定字节串，供文本资产摘要计算。"""
    validate_json(value)
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (ValueError, UnicodeError) as error:
        raise PreparedTextError("PREPARED_TEXT_INVALID_ENCODING") from error


def contains_reference(value):
    """递归检测尚未展开的预制文本引用。"""
    if isinstance(value, dict):
        return REFERENCE in value or any(contains_reference(v) for v in value.values())
    return isinstance(value, list) and any(contains_reference(v) for v in value)


class PreparedTextStore:
    """按产品及内容哈希保存固定文字，供计划编译时读取。"""

    def __init__(self, root, *, project_id="example", max_text_chars=20000):
        if not isinstance(project_id, str) or not re.fullmatch(
            r"[a-z][a-z0-9_-]{0,63}", project_id
        ):
            fail("INVALID_PROJECT")
        if type(max_text_chars) is not int or max_text_chars < 1:
            fail("INVALID_TEXT_LIMIT")
        self.root = Path(root).resolve()
        self.project_id = project_id
        self.max_text_chars = max_text_chars

    def _body(self, text, scenario_id, source, context):
        if not isinstance(text, str) or len(text) > self.max_text_chars:
            fail("INVALID_TEXT")
        if any(not isinstance(v, str) or not v.strip() for v in (scenario_id, source)):
            fail("PROVENANCE_REQUIRED")
        context = {} if context is None else context
        if not isinstance(context, dict):
            fail("INVALID_CONTEXT")
        validate_json(context)
        if contains_reference(context):
            fail("CONTEXT_MUST_BE_LITERAL")
        if len(canonical(context)) > 65536:
            fail("CONTEXT_TOO_LARGE")
        return {
            "schema": 1,
            "project_id": self.project_id,
            "scenario_id": scenario_id,
            "source": source,
            "context": copy.deepcopy(context),
            "text": text,
        }

    def _path(self, asset_id):
        if not isinstance(asset_id, str) or not re.fullmatch(r"[0-9a-f]{64}", asset_id):
            fail("INVALID_ID")
        return self.root / (asset_id + ".json")

    def _read(self, asset_id):
        path = self._path(asset_id)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as handle:
                info = os.fstat(handle.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_size > self.max_text_chars * 6 + 262144
                ):
                    fail("INVALID_FILE")
                asset = json.loads(handle.read())
        except FileNotFoundError as error:
            raise PreparedTextError("PREPARED_TEXT_NOT_FOUND: " + asset_id) from error
        except (OSError, ValueError, UnicodeError, RecursionError) as error:
            raise PreparedTextError("PREPARED_TEXT_INVALID_FILE: " + asset_id) from error
        if not isinstance(asset, dict) or set(asset) != {
            "schema",
            "project_id",
            "scenario_id",
            "source",
            "context",
            "text",
            "asset_id",
        }:
            fail("INVALID_ASSET")
        if not isinstance(asset["context"], dict):
            fail("INVALID_CONTEXT")
        if asset["project_id"] != self.project_id:
            fail("PROJECT_MISMATCH")
        body = self._body(asset["text"], asset["scenario_id"], asset["source"], asset["context"])
        if (
            type(asset["schema"]) is not int
            or asset["schema"] != 1
            or asset["asset_id"] != asset_id
            or hashlib.sha256(canonical(body)).hexdigest() != asset_id
        ):
            fail("INTEGRITY_MISMATCH")
        return asset

    def put(self, text, *, scenario_id, source, context=None):
        """校验文本与来源后不可变发布，返回可写进计划的引用。"""
        body = self._body(text, scenario_id, source, context)
        asset_id = hashlib.sha256(canonical(body)).hexdigest()
        path = self._path(asset_id)
        raw = canonical({**body, "asset_id": asset_id})
        if len(raw) > self.max_text_chars * 6 + 262144:
            fail("ASSET_TOO_LARGE")
        self.root.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".prepared-", suffix=".tmp", dir=self.root)
        temporary = Path(name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(temporary, path)  # atomic publish; never replace an existing asset
                directory = os.open(self.root, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            except FileExistsError:
                self._read(asset_id)  # an existing corrupt asset must not be repaired silently
        finally:
            temporary.unlink(missing_ok=True)
        return {REFERENCE: asset_id}

    def get(self, asset_id, *, context=None):
        """按引用加载文本，并核对产品、摘要与上下文。"""
        asset = self._read(asset_id)
        effective = {} if context is None else context
        if not isinstance(effective, dict):
            fail("INVALID_EFFECTIVE_CONTEXT")
        canonical(effective)
        for key, expected in asset["context"].items():
            if key not in effective or canonical(effective[key]) != canonical(expected):
                fail("CONTEXT_MISMATCH: " + key)
        return asset


def resolve_prepared_spec(spec, store):
    """递归展开计划中的固定文字引用，并记录资产来源及绑定上下文。"""
    if not isinstance(spec, dict):
        fail("INVALID_SPEC")
    validate_json(spec)
    inputs = spec.get("inputs", {})
    if not isinstance(inputs, dict):
        fail("INVALID_INPUTS")
    receipts = []

    class Inputs:
        def __init__(self, values, prefix, paths=None):
            self.values = values
            self.prefix = prefix
            self.paths = paths or {}
            self.cache = {}
            self.pending = set()

        def key(self, key):
            if key not in self.values:
                fail("CONTEXT_KEY_MISSING: " + key)
            if key in self.pending:
                fail("CYCLIC_CONTEXT: " + key)
            if key not in self.cache:
                self.pending.add(key)
                try:
                    self.cache[key] = resolve(
                        self.values[key], self, self.paths.get(key, (*self.prefix, key))
                    )
                finally:
                    self.pending.remove(key)
            return copy.deepcopy(self.cache[key])

    def resolve(value, namespace, path):
        if isinstance(value, dict):
            if REFERENCE in value:
                if set(value) != {REFERENCE}:
                    fail("INVALID_REFERENCE: " + repr(path))
                asset = store._read(value[REFERENCE])
                context = {key: namespace.key(key) for key in asset["context"]}
                asset = store.get(value[REFERENCE], context=context)
                receipts.append(
                    {
                        "path": list(path),
                        "asset_id": asset["asset_id"],
                        "project_id": asset["project_id"],
                        "scenario_id": asset["scenario_id"],
                        "source": asset["source"],
                        "context": copy.deepcopy(asset["context"]),
                        "asset_path": str(store._path(asset["asset_id"])),
                        "text_sha256": hashlib.sha256(asset["text"].encode("utf-8")).hexdigest(),
                    }
                )
                return asset["text"]
            return {key: resolve(item, namespace, (*path, key)) for key, item in value.items()}
        if isinstance(value, list):
            return [resolve(item, namespace, (*path, i)) for i, item in enumerate(value)]
        return copy.deepcopy(value)

    namespace = Inputs(inputs, ("inputs",))
    resolved_inputs = {name: namespace.key(name) for name in inputs}
    result = {}
    for key, value in spec.items():
        if key == "inputs":
            result[key] = copy.deepcopy(resolved_inputs)
        elif key == "actions":
            if not isinstance(value, list):
                fail("INVALID_ACTIONS")
            result[key] = []
            for index, action in enumerate(value):
                if not isinstance(action, dict):
                    fail("INVALID_ACTION")
                effective = dict(resolved_inputs)
                paths = {name: ("inputs", name) for name in inputs}
                for overlay in OVERLAYS:
                    data = action.get(overlay, {})
                    if not isinstance(data, dict):
                        fail("INVALID_ACTION_INPUTS: " + overlay)
                    effective.update(data)
                    paths.update({name: ("actions", index, overlay, name) for name in data})
                local = Inputs(effective, ("actions", index), paths=paths)
                result[key].append(resolve(action, local, ("actions", index)))
        else:
            result[key] = resolve(value, namespace, (key,))
    return result, receipts
