"""兼容旧导入路径的入口。实际能力维护在 runner_core 或 products/example，同一功能不要在此复制实现。"""

from runner_core.bug_drafts import *  # noqa: F403
from runner_core.bug_drafts import write_draft as write_draft

if __name__ == "__main__":
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser()
    parser.add_argument("--finding", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    print(
        json.dumps(
            write_draft(json.loads(Path(args.finding).read_text()), args.output),
            ensure_ascii=False,
        )
    )
