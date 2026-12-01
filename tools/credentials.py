"""安全配置本人凭据和可选服务；秘密只经终端隐藏输入写入私有本机文件。

非秘密profile先完整校验，端点/协议等变更先要求显式替换。新辅助Key使用独立
文件，配置最后原子指向它；提交失败回滚，不覆盖旧配置仍可能引用的辅助Key。
"""

import argparse
import fcntl
import getpass
import json
import math
import os
import re
import shlex
import stat
import sys
import uuid
import warnings
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "execution-runtime"))
from runner_core.local_config import runtime_settings  # noqa: E402

PROVIDERS = {"openai-compatible", "anthropic-compatible", "codex-subscription"}
AUX_FIELDS = {
    "enabled",
    "provider",
    "model",
    "base_url",
    "reasoning",
    "timeout_s",
    "max_output_tokens",
    "response_model_aliases",
    "codex_binary",
}
RUNTIME_FIELDS = AUX_FIELDS | {"key_file", "endpoint_bound_to"}
SECRET_NAMES = {
    "key",
    "apikey",
    "accesstoken",
    "token",
    "authorization",
    "password",
    "secret",
    "clientsecret",
    "credential",
    "credentials",
    "headers",
    "auth",
    "xapikey",
    "privatekey",
    "bearertoken",
    "refreshtoken",
}
MAX_JSON_BYTES = 65536


def private_file(path, *, allow_missing=False, limit=16384):
    """只stat本人私有普通文件，不读秘密；已有文件无论复用或替换都核对权限。"""
    path = Path(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        if allow_missing:
            return False
        raise ValueError("PRIVATE_FILE_MISSING") from None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("PRIVATE_FILE_NOT_REGULAR")
    if info.st_uid != os.getuid():
        raise ValueError("PRIVATE_FILE_OWNER_MISMATCH")
    if info.st_mode & 0o077 or not info.st_mode & stat.S_IRUSR:
        raise ValueError("PRIVATE_FILE_PERMISSIONS")
    if not 0 < info.st_size <= limit:
        raise ValueError("PRIVATE_FILE_SIZE")
    return True


def check_private_path(path, root):
    """输出必须位于本副本local且祖先非符号链接，防止写到外部共享目录。"""
    root, path = Path(root).absolute(), Path(path).absolute()
    try:
        relative = path.relative_to(root / "local")
    except ValueError:
        raise ValueError("PRIVATE_PATH_OUTSIDE_LOCAL") from None
    current = root
    for part in ("local", *relative.parts[:-1]):
        current = current / part
        if current.is_symlink():
            raise ValueError("PRIVATE_PATH_SYMLINK")
        if current.exists() and (not current.is_dir() or current.stat().st_uid != os.getuid()):
            raise ValueError("PRIVATE_DIRECTORY_OWNER_MISMATCH")
    if path.is_symlink():
        raise ValueError("PRIVATE_FILE_SYMLINK")


def write_private(path, content, *, replace=False, root=ROOT):
    """原子写0600文件；保留已有文件前也做元数据检查，不接受不安全旧Key。"""
    path = Path(path)
    check_private_path(path, root)
    exists = private_file(path, allow_missing=True, limit=MAX_JSON_BYTES)
    if exists and not replace:
        return "KEPT_EXISTING"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content.encode("utf-8") if isinstance(content, str) else content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return "SAVED"


def safe_endpoint(value):
    """与实际文字提供方一致仅接收HTTPS，无账号/查询串/片段，绝不接受明文HTTP。"""
    try:
        parts = urlsplit(value)
        if not isinstance(value, str) or parts.scheme != "https":
            raise ValueError("HTTPS_PROVIDER_REQUIRED")
        if not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
            raise ValueError("INVALID_PROVIDER_ENDPOINT")
        _ = parts.port
    except (TypeError, AttributeError):
        raise ValueError("INVALID_PROVIDER_ENDPOINT") from None
    return value.rstrip("/")


def check_plain_json(value, *, depth=0):
    """有限非秘密JSON；禁认证键及header容器，避免profile把秘密混入业务字段。"""
    if depth > 8:
        raise ValueError("PROFILE_JSON_TOO_DEEP")
    if isinstance(value, dict):
        if len(value) > 100:
            raise ValueError("PROFILE_JSON_TOO_LARGE")
        for key, child in value.items():
            normalized = re.sub(r"[^a-z0-9]", "", str(key).lower())
            if normalized in SECRET_NAMES:
                raise ValueError("PROFILE_MUST_NOT_CONTAIN_SECRETS")
            check_plain_json(child, depth=depth + 1)
    elif isinstance(value, list):
        if len(value) > 100:
            raise ValueError("PROFILE_JSON_TOO_LARGE")
        for child in value:
            check_plain_json(child, depth=depth + 1)
    elif value is not None and type(value) not in {str, int, float, bool}:
        raise ValueError("PROFILE_JSON_INVALID_VALUE")
    elif type(value) is float and not math.isfinite(value):
        raise ValueError("PROFILE_JSON_INVALID_VALUE")


def normalize_aux(value):
    """只接收已支持服务字段；关闭思考规则缺失时在输入秘密之前拒绝。"""
    if not isinstance(value, dict) or set(value) - AUX_FIELDS:
        raise ValueError("INVALID_AUXILIARY_PROFILE_FIELDS")
    check_plain_json(value)
    if type(value.get("enabled")) is not bool:
        raise ValueError("AUXILIARY_ENABLED_REQUIRED")
    if value["enabled"] is False:
        return {"enabled": False}
    provider, model = value.get("provider"), value.get("model")
    if provider not in PROVIDERS or not isinstance(model, str) or not model.strip():
        raise ValueError("INVALID_AUXILIARY_PROFILE")
    if len(model) > 256 or any(character in model for character in "\r\n"):
        raise ValueError("INVALID_AUXILIARY_MODEL")
    result = dict(value)
    result["model"] = model.strip()
    reasoning = result.get("reasoning")
    if (
        not isinstance(reasoning, dict)
        or set(reasoning) - {"mode", "request"}
        or reasoning.get("mode") != "none"
    ):
        raise ValueError("NEEDS_PROVIDER_RULE")
    if provider != "codex-subscription":
        result["base_url"] = safe_endpoint(result.get("base_url"))
        rule = reasoning.get("request")
        if not isinstance(rule, dict) or not rule or len(json.dumps(rule)) > 8192:
            raise ValueError("NEEDS_PROVIDER_RULE")
        protected = {
            "model",
            "messages",
            "system",
            "max_tokens",
            "stream",
            "tools",
            "tool_choice",
            "response_format",
            "input",
            "prompt",
        }
        if protected.intersection(rule):
            raise ValueError("NEEDS_PROVIDER_RULE")
        if (
            rule.get("reasoning_effort", "none") != "none"
            or rule.get("enable_thinking", False) is not False
        ):
            raise ValueError("NEEDS_PROVIDER_RULE")
        if isinstance(rule.get("thinking"), dict) and rule["thinking"].get("type") in {
            "enabled",
            "adaptive",
        }:
            raise ValueError("NEEDS_PROVIDER_RULE")
    elif "base_url" in result:
        raise ValueError("SUBSCRIPTION_ENDPOINT_NOT_APPLICABLE")
    for field, low, high in [("timeout_s", 5, 120), ("max_output_tokens", 1, 8192)]:
        if field in result and (type(result[field]) is not int or not low <= result[field] <= high):
            raise ValueError("INVALID_AUXILIARY_LIMIT")
    aliases = result.get("response_model_aliases", [])
    if not isinstance(aliases, list) or any(
        not isinstance(item, str) or not item for item in aliases
    ):
        raise ValueError("INVALID_AUXILIARY_MODEL_ALIASES")
    if "codex_binary" in result:
        if not isinstance(result["codex_binary"], str) or not result["codex_binary"]:
            raise ValueError("AUXILIARY_CODEX_BINARY_UNAVAILABLE")
        binary = Path(result["codex_binary"]).expanduser()
        if not binary.is_absolute() or not binary.is_file() or not os.access(binary, os.X_OK):
            raise ValueError("AUXILIARY_CODEX_BINARY_UNAVAILABLE")
    return result


def validate_profile(value):
    """严格限定非秘密profile层次，未知字段和秘密别名在任何写入/提示前拒绝。"""
    if not isinstance(value, dict) or set(value) - {"auxiliary", "gitee"}:
        raise ValueError("INVALID_SETUP_PROFILE_FIELDS")
    check_plain_json(value)
    result = dict(value)
    if "auxiliary" in value:
        result["auxiliary"] = normalize_aux(value["auxiliary"])
    if "gitee" in value:
        gitee = value["gitee"]
        if (
            not isinstance(gitee, dict)
            or set(gitee) != {"enabled"}
            or type(gitee["enabled"]) is not bool
        ):
            raise ValueError("INVALID_GITEE_PROFILE")
    if len(json.dumps(result)) > MAX_JSON_BYTES:
        raise ValueError("PROFILE_JSON_TOO_LARGE")
    return result


def read_profile(path):
    """有限读取非秘密profile，空路径仅表示未指定，不会激活任何默认模型。"""
    if not path:
        return {}
    raw = Path(path).read_bytes()
    if len(raw) > MAX_JSON_BYTES:
        raise ValueError("PROFILE_JSON_TOO_LARGE")
    return validate_profile(json.loads(raw))


def existing_auxiliary(root):
    """读取受保护的服务元数据，不读取Key内容；返回原配置供比较与回滚。"""
    path = Path(root) / "local/auxiliary.json"
    check_private_path(path, root)
    if not private_file(path, allow_missing=True, limit=MAX_JSON_BYTES):
        return None
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("INVALID_EXISTING_AUXILIARY_CONFIG")
    return value


def comparison_config(value):
    """比较服务语义而非密钥文件名，默认值等价，不让新端点复用旧Key。"""
    if set(value) - RUNTIME_FIELDS:
        raise ValueError("INVALID_EXISTING_AUXILIARY_CONFIG")
    result = normalize_aux({key: item for key, item in value.items() if key in AUX_FIELDS})
    if result["enabled"]:
        result.setdefault("timeout_s", 45)
        result.setdefault("max_output_tokens", 2048)
        result.setdefault("response_model_aliases", [])
    return result


def verify_existing_auxiliary_key(value):
    """复用前同时核对协议配置的端点绑定与本人Key文件元数据。"""
    if value.get("enabled") and value.get("provider") != "codex-subscription":
        if safe_endpoint(value.get("endpoint_bound_to")) != safe_endpoint(value.get("base_url")):
            raise ValueError("AUXILIARY_KEY_ENDPOINT_MISMATCH")
        path = value.get("key_file")
        if not isinstance(path, str) or not Path(path).is_absolute():
            raise ValueError("AUXILIARY_KEY_FILE_REQUIRED")
        private_file(path)


def preflight_auxiliary(profile, previous, *, replace):
    """服务变更先拒绝；明确disabled直接生效，未指定aux时保留原配置。"""
    if "auxiliary" not in profile:
        return
    desired = profile["auxiliary"]
    if not desired["enabled"] or previous is None:
        return
    try:
        changed = comparison_config(previous) != comparison_config(desired)
        if not changed:
            verify_existing_auxiliary_key(previous)
    except (ValueError, TypeError, OSError):
        changed = True
    if changed and not replace:
        raise ValueError("NEEDS_EXPLICIT_REPLACEMENT")


def hidden_input(prompt):
    """无法关闭回显时直接失败，禁止getpass回退成可见的普通输入。"""
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass(prompt)


def commit_files(staged, *, root):
    """配置最后提交；任一步失败恢复原文件，只删除本次新建文件。"""
    backups, attempted = {}, []
    secret_backup_reads = 0
    for path in staged:
        check_private_path(path, root)
        if private_file(path, allow_missing=True, limit=MAX_JSON_BYTES):
            backups[path] = path.read_bytes()
            secret_backup_reads += "secrets" in path.parts
        else:
            backups[path] = None
    try:
        for path, content in staged.items():
            attempted.append(path)
            write_private(path, content, replace=True, root=root)
    except (OSError, ValueError):
        incomplete = False
        for path in reversed(attempted):
            try:
                if backups[path] is None:
                    path.unlink(missing_ok=True)
                else:
                    write_private(path, backups[path], replace=True, root=root)
            except (OSError, ValueError):
                incomplete = True
        raise ValueError(
            "CREDENTIAL_TRANSACTION_ROLLBACK_INCOMPLETE"
            if incomplete
            else "CREDENTIAL_TRANSACTION_ABORTED"
        ) from None
    return {"secret_backup_reads": secret_backup_reads}


def credential_status(root=ROOT):
    """只读文件元数据/服务配置，不读取秘密，准确区分禁用、缺Key和缺规则。"""
    root = Path(root)

    def ready(name):
        try:
            return private_file(root / "local/secrets" / name)
        except (OSError, ValueError):
            return False

    auxiliary = "OPTIONAL_NOT_CONFIGURED"
    try:
        current = existing_auxiliary(root)
        if current is not None:
            if current.get("enabled") is False:
                auxiliary = "DISABLED_BY_CONFIGURATION"
            else:
                comparison_config(current)
                verify_existing_auxiliary_key(current)
                auxiliary = "CONFIGURED_NEEDS_PROVIDER_PROBE"
    except (OSError, ValueError, TypeError):
        auxiliary = "NEEDS_AUXILIARY_CONFIGURATION_REPAIR"
    # 凭据和运行包有不同生命周期。补Key只提示重建，不热改正在运行的冻结包。
    refresh_required = False
    if ready("jev.key"):
        try:
            project = json.loads(
                (root / "execution-runtime/projects/example/project.json").read_text(encoding="utf-8")
            )
            configured_key = runtime_settings(root, project.get("jev_runtime")).get("key_file")
            refresh_required = (
                not configured_key
                or Path(configured_key).expanduser().absolute()
                != (root / "local/secrets/jev.key").absolute()
            )
        except (OSError, ValueError, TypeError, AttributeError):
            refresh_required = True
    return {
        "status": "CONFIGURATION_STATUS",
        "features": {
            "fixed_actions_and_local_bugs": "AVAILABLE_WITH_BROWSER_AND_PLAN",
            "jev_target_recovery": "CREDENTIAL_CONFIGURED_NEEDS_LIVE_PROBE"
            if ready("jev.key")
            else "NEEDS_JEV_KEY",
            "auxiliary_exploration_text": auxiliary,
            "gitee_sync": "TOKEN_SAVED_NEEDS_API_CONTRACT"
            if ready("gitee.token")
            else "OPTIONAL_NOT_CONFIGURED",
            "product_login": "USE_RECEIVERS_OWN_CHROME_LOGIN",
        },
        "model_calls": 0,
        "credential_content_read": False,
        "runtime_refresh_required": refresh_required,
        "next_command": ["python3", "runner.py", "configure"]
        if refresh_required
        else ["python3", "runner.py", "credentials", "--check"],
    }


def configure_credentials(*, root=ROOT, profile=None, replace=False, ask=None, secret=None):
    """先校验端点/规则和旧状态再隐藏输入；失败不把新Key绑定到旧服务。"""
    root = Path(root).resolve()
    profile = validate_profile({} if profile is None else profile)
    ask, secret = ask or input, secret or hidden_input
    previous = existing_auxiliary(root)
    preflight_auxiliary(profile, previous, replace=replace)
    # 固定凭据也先校验，不能保留不安全的旧文件后再读取新秘密。
    for name in ("jev.key", "gitee.token"):
        path = root / "local/secrets" / name
        check_private_path(path, root)
        private_file(path, allow_missing=True)
    if "auxiliary" not in profile and previous is None:
        choice = (
            ask("辅助模型：0暂不配置 / 1兼容OpenAI / 2兼容Anthropic / 3本人Codex订阅 [0]：").strip()
            or "0"
        )
        providers = {
            "1": "openai-compatible",
            "2": "anthropic-compatible",
            "3": "codex-subscription",
        }
        if choice not in {"0", *providers}:
            raise ValueError("INVALID_PROVIDER_SELECTION")
        if choice != "0":
            auxiliary = {
                "enabled": True,
                "provider": providers[choice],
                "model": ask("本人可用模型名称：").strip(),
                "reasoning": {"mode": "none"},
            }
            if choice != "3":
                auxiliary["base_url"] = ask("已核实的HTTPS API根地址：").strip()
                raw = ask("Agent已核实的关闭字段JSON（留空则NEEDS_PROVIDER_RULE）：").strip()
                auxiliary["reasoning"]["request"] = json.loads(raw) if raw else None
            profile = validate_profile({**profile, "auxiliary": auxiliary})
    preflight_auxiliary(profile, previous, replace=replace)
    local = root / "local"
    check_private_path(local / ".credentials.lock", root)
    local.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(local, 0o700)
    lock_descriptor = os.open(
        local / ".credentials.lock", os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600
    )
    with os.fdopen(lock_descriptor, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = existing_auxiliary(root)
        if current != previous:
            raise ValueError("CREDENTIAL_CONFIGURATION_CHANGED")
        staged, saved = {}, []

        def capture_fixed(name, prompt):
            path = root / "local/secrets" / name
            exists = private_file(path, allow_missing=True)
            if exists and not replace:
                saved.append({"name": name, "status": "KEPT_EXISTING"})
                return path
            value = secret(prompt).strip()
            if not value:
                return path if exists else None
            if any(character in value for character in "\r\n") or len(value) > 16384:
                raise ValueError("INVALID_CREDENTIAL_INPUT")
            staged[path] = value + "\n"
            saved.append({"name": name, "status": "SAVED"})
            return path

        capture_fixed("jev.key", "Jev Key（隐藏输入；留空保持原值或暂不启用）：")
        auxiliary = profile.get("auxiliary")
        desired_config = None
        if auxiliary is not None:
            if not auxiliary["enabled"]:
                desired_config = {"enabled": False}
            elif previous is not None and not replace:
                # 预检已证实完全相同且Key安全；不问Key、不重写配置。
                saved.append({"name": "auxiliary", "status": "KEPT_EXISTING"})
            else:
                desired_config = dict(auxiliary)
                if auxiliary["provider"] != "codex-subscription":
                    value = secret("辅助模型Key（隐藏输入，仅绑定当前已核实接口）：").strip()
                    if not value:
                        raise ValueError("AUXILIARY_KEY_REQUIRED")
                    if any(character in value for character in "\r\n") or len(value) > 16384:
                        raise ValueError("INVALID_CREDENTIAL_INPUT")
                    key_file = root / "local/secrets" / ("auxiliary-" + uuid.uuid4().hex + ".key")
                    if key_file.exists() or key_file.is_symlink():
                        raise ValueError("AUXILIARY_VERSIONED_KEY_ALREADY_EXISTS")
                    staged[key_file] = value + "\n"
                    desired_config.update(
                        key_file=str(key_file), endpoint_bound_to=auxiliary["base_url"]
                    )
                    saved.append({"name": "auxiliary", "status": "SAVED"})
        gitee = profile.get("gitee")
        configure_gitee = gitee.get("enabled") if gitee is not None else False
        if gitee is None and not private_file(
            root / "local/secrets/gitee.token", allow_missing=True
        ):
            configure_gitee = (
                ask("是否配置Gitee Token？本地Bug不需要 [y/N]：").strip().lower() == "y"
            )
        if configure_gitee:
            capture_fixed("gitee.token", "本人Gitee Token（隐藏输入；API契约另配）：")
        variables = {
            "TYPESAFE_KEY_FILE": str(root / "local/secrets/jev.key"),
            "RUNNER_AUX_CONFIG": str(root / "local/auxiliary.json"),
            "RUNNER_GITEE_CONFIG": str(root / "local/gitee.json"),
        }
        staged[local / "runner.env"] = (
            "# 仅本机配置路径，无Key原文，不修改全局shell\n"
            + "\n".join(
                "export " + key + "=" + shlex.quote(value) for key, value in variables.items()
            )
            + "\n"
        )
        # 新Key文件先准备，服务配置作为最后指针提交。旧版本Key永不覆盖/删除。
        if desired_config is not None:
            staged[local / "auxiliary.json"] = (
                json.dumps(desired_config, ensure_ascii=False, indent=2) + "\n"
            )
        transaction = commit_files(staged, root=root)
    return {
        **credential_status(root),
        "saved": saved,
        "credential_content_read": bool(transaction["secret_backup_reads"]),
        "environment_file": str(local / "runner.env"),
    }


def main(argv=None):
    """--check零秘密读取；交互只在本人终端进行，不接受聊天或管道输入Key。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path)
    parser.add_argument("--replace", action="store_true", help="明确替换已有本人配置/凭据")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.check:
            report = credential_status()
        else:
            if not sys.stdin.isatty():
                print(
                    json.dumps(
                        {
                            "status": "RUN_IN_OWN_TERMINAL",
                            "reason": "隐藏输入需要本人终端；不要把Key发给Agent",
                        },
                        ensure_ascii=False,
                    )
                )
                return 2
            report = configure_credentials(profile=read_profile(args.profile), replace=args.replace)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    except (
        OSError,
        ValueError,
        TypeError,
        EOFError,
        KeyboardInterrupt,
        getpass.GetPassWarning,
    ) as error:
        # 只输出本模块固定代号；不回显参数、配置、异常正文或任何秘密。
        allowed = {
            "NEEDS_EXPLICIT_REPLACEMENT",
            "NEEDS_PROVIDER_RULE",
            "AUXILIARY_KEY_REQUIRED",
            "PROFILE_MUST_NOT_CONTAIN_SECRETS",
            "CREDENTIAL_TRANSACTION_ABORTED",
            "CREDENTIAL_TRANSACTION_ROLLBACK_INCOMPLETE",
            "CREDENTIAL_CONFIGURATION_CHANGED",
            "HTTPS_PROVIDER_REQUIRED",
            "PRIVATE_FILE_PERMISSIONS",
            "PRIVATE_FILE_OWNER_MISMATCH",
            "PRIVATE_FILE_NOT_REGULAR",
            "PRIVATE_FILE_SYMLINK",
            "INVALID_SETUP_PROFILE_FIELDS",
        }
        code = (
            str(error)
            if isinstance(error, ValueError) and str(error) in allowed
            else "CREDENTIAL_SETUP_INCOMPLETE"
        )
        print(json.dumps({"status": code, "model_calls": 0, "secrets_printed": False}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
