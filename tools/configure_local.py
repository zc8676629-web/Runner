"""配置接收方自己的源码和运行路径，生成动作冻结包，不连接浏览器或模型。

只保存明确给出的凭据文件路径，不读取或复制 Key；正式执行仍须当前页面验证。
"""

import argparse
import fcntl
import importlib
import json
import os
import stat
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "execution-runtime"))
from runner_core.local_config import current_runtime_path, runtime_settings  # noqa: E402


def resolve_jev_key(root, explicit=None, configured=None):
    """仅选择凭据路径：显式输入优先；未传入时复用本人新Key或原配置。"""
    if explicit is not None:
        candidate = Path(explicit).expanduser().absolute()
    else:
        local = Path(root) / "local/secrets/jev.key"
        candidate = (
            local if local.is_file() else (Path(configured).expanduser() if configured else None)
        )
    if candidate is None:
        return None
    if not candidate.is_absolute() or not candidate.is_file():
        raise ValueError("Credential file path does not exist; no content was read")
    return candidate.resolve()


class ConfigurationError(RuntimeError):
    """只暴露稳定错误代号，不附带可能包含私有配置的底层异常。"""


@contextmanager
def configuration_lock(root):
    """本机配置锁覆盖读取、冻结、发布与回滚；并发请求立即明确拒绝。"""
    local = Path(root) / "local"
    local.mkdir(exist_ok=True, mode=0o700)
    metadata = local.lstat()
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid():
        raise ConfigurationError("CONFIGURATION_LOCK_UNSAFE")
    os.chmod(local, 0o700)
    descriptor = os.open(
        local / ".configure.lock",
        os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid():
            raise ConfigurationError("CONFIGURATION_LOCK_UNSAFE")
        os.fchmod(descriptor, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ConfigurationError("CONFIGURATION_BUSY") from None
        try:
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def restore_bytes(path, snapshot):
    """独立于发布函数恢复原始字节和权限，首次配置失败则移除未采用的指针。"""
    if snapshot is None:
        path.unlink(missing_ok=True)
        return
    content, mode = snapshot
    descriptor, temporary = tempfile.mkstemp(prefix=path.name + ".rollback-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def configure_release(
    root, python, explicit_key, version, *, build, freeze, atomic, product_id="example"
):
    """发布一个新冻结版本；任一步失败恢复原配置/指针，保留未采用发布物。"""
    root = Path(root)
    with configuration_lock(root):
        release = root / "action-library/versions" / version
        if release.exists():
            raise ConfigurationError("CONFIGURATION_VERSION_EXISTS")
        project_path = root / "execution-runtime/projects" / product_id / "project.json"
        project = json.loads(project_path.read_text())
        config_path = root / "local/runtime.json"
        pointer_path = current_runtime_path(root, product_id)
        pointer_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        snapshots = {
            path: (path.read_bytes(), stat.S_IMODE(path.stat().st_mode)) if path.exists() else None
            for path in (config_path, pointer_path)
        }
        config = {"schema": 1, "jev_runtime": runtime_settings(root, project.get("jev_runtime"))}
        key_file = resolve_jev_key(
            root, explicit_key, config.get("jev_runtime", {}).get("key_file")
        )
        config["jev_runtime"] = {
            "python": str(python),
            "jev_project": str(root / "vendor/jev-ultrafast"),
            "key_file": str(key_file) if key_file else None,
            "model": "jev-1.13.0",
        }
        try:
            # freeze经公共加载器固定本机配置；共享产品定义始终保持原始字节。
            atomic(config_path, config)
            os.chmod(config_path, 0o600)
            registry = build(version)
            freeze(release, registry)
            (root / "bug-drafts").mkdir(exist_ok=True)
            atomic(
                pointer_path,
                {
                    "version": version,
                    "project_id": product_id,
                    "registry": str(release / "actions.json"),
                    "release": str(release),
                    "status": "local_release_created_requires_current_page_verification",
                    "formal_execution_enabled": False,
                    "credential_path_configured": key_file is not None,
                },
            )
            os.chmod(pointer_path, 0o600)
        except (Exception, KeyboardInterrupt):
            failed = False
            for path, snapshot in snapshots.items():
                try:
                    restore_bytes(path, snapshot)
                except OSError:
                    failed = True
            raise ConfigurationError(
                "CONFIGURATION_ROLLBACK_INCOMPLETE" if failed else "CONFIGURATION_ABORTED"
            ) from None
        return {
            "status": "LOCAL_RELEASE_CREATED",
            "version": version,
            "formal_execution_enabled": False,
            "credential_content_read": False,
            "browser_connections": 0,
            "model_calls": 0,
        }


def main():
    """核对本机路径并发布新版本，已有冻结版本不覆盖。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--python", default=sys.executable, help="Receiver Python 3.12+ with Jev dependencies"
    )
    parser.add_argument(
        "--key-file", type=Path, help="Receiver credential file; only its path is saved"
    )
    parser.add_argument("--version", default=datetime.now().strftime("local-%Y%m%d-%H%M%S"))
    parser.add_argument("--product", default="example", help="已注册产品ID，不借用其他产品配置")
    args = parser.parse_args()
    if not args.version or any(
        c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
        for c in args.version
    ):
        parser.error("Version must be a single directory name")
    python = Path(args.python).expanduser().absolute()
    if not python.is_file() or not os.access(python, os.X_OK):
        parser.error("Python executable does not exist")
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT / "execution-runtime"))
    from actions import product_metadata
    from runner_core.action_plans import freeze_release
    from runner_core.engine import atomic_json

    try:
        metadata = product_metadata(args.product)

        def build(version):
            """经受信产品目录选择当前产品的 Action 工厂。"""
            module, factory = metadata["builder"].split(":")
            return getattr(importlib.import_module(module), factory)(version)

        report = configure_release(
            ROOT,
            python,
            args.key_file,
            args.version,
            build=build,
            freeze=freeze_release,
            atomic=atomic_json,
            product_id=args.product,
        )
    except (ConfigurationError, OSError, ValueError, TypeError):
        # 不打印底层异常；完整失败状态靠固定代号与原配置恢复来表达。
        error = sys.exc_info()[1]
        code = str(error) if isinstance(error, ConfigurationError) else "CONFIGURATION_INVALID"
        print(json.dumps({"status": code, "model_calls": 0, "browser_connections": 0}))
        return 2
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
