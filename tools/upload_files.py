"""为上传准备本机文件清单；只生成元数据，不上传、不连接浏览器。"""

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "execution-runtime"))
from runner_core.uploads import file_evidence, prepare_files  # noqa: E402


def main(argv=None):
    """显式列出文件并原子写入新清单，拒绝覆盖既有计划输入。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["prepare"])
    parser.add_argument("--file", action="append", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--timeout-ms", type=int, default=30000)
    args = parser.parse_args(argv)
    output = args.output.expanduser().absolute()
    if output.exists():
        parser.error("清单已存在，请使用新文件名，避免改变已固定的测试输入")
    try:
        spec = prepare_files(args.file, timeout_ms=args.timeout_ms)
        output.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=".upload-", dir=output.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(spec, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            # link 只在目标不存在时发布完整清单，并发准备不能覆盖对方结果。
            os.link(temporary, output)
        finally:
            Path(temporary).unlink(missing_ok=True)
    except (OSError, ValueError) as error:
        print(
            json.dumps(
                {
                    "status": "UPLOAD_PREPARATION_FAILED",
                    "reason": str(error) if isinstance(error, ValueError) else type(error).__name__,
                }
            )
        )
        return 2
    print(
        json.dumps(
            {
                "status": "UPLOAD_FILES_PREPARED",
                "output": str(output),
                "files": file_evidence(spec),
                "browser_connections": 0,
                "uploads": 0,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
