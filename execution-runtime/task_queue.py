"""兼容旧导入路径的入口。实际能力维护在 runner_core 或 products/example，同一功能不要在此复制实现。"""

from runner_core.task_queue import *  # noqa: F403
from runner_core.task_queue import TaskQueue as TaskQueue

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--project", default="example")
    parser.add_argument("--session-file", default="/tmp/runner_session.json")
    args = parser.parse_args()
    print(TaskQueue(args.root, project_id=args.project).run(args.session_file), flush=True)
