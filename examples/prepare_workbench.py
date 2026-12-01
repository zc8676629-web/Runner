"""在本机工作台准备三条合成路线，供体验三标签调度。"""

import json
import subprocess
import sys
from pathlib import Path
from tempfile import mkdtemp

ROOT = Path(__file__).resolve().parents[1]


def runner(*arguments):
    """通过统一入口准备路线及工作台数据。"""
    output = subprocess.check_output(
        [sys.executable, "runner.py", *map(str, arguments)],
        cwd=ROOT,
        text=True,
    )
    return json.loads(output)


def main():
    """仅新增示例项目和待入队路线，无浏览器连接或预置执行结果。"""
    local = ROOT / "local"
    local.mkdir(exist_ok=True, mode=0o700)
    folder = Path(mkdtemp(prefix="workbench-example-", dir=local))
    ready = folder / "prepared"
    runner("actions", "prepare", "--spec", ROOT / "examples/route.json", "--output", ready)
    spec = json.loads((ready / "spec.json").read_text(encoding="utf-8"))
    grant = folder / "authorization.json"
    grant.write_text(
        json.dumps({
            "confirmed": True,
            "project_id": "example",
            "create_limit": 0,
            "ppt_limit": 0,
        }),
        encoding="utf-8",
    )
    project = runner(
        "workbench", "create-project", "--name", "Runner 本地表单示例", "--product", "example",
    )["id"]
    for index in range(1, 4):
        route = folder / f"route-{index}.json"
        spec["inputs"]["name"] = f"Sample text {index}"
        route.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
        runner(
            "workbench", "test-set-add", "--project", project, "--title", f"填写示例字段 {index}",
            "--spec", route, "--release", ready / "release", "--authorization", grant,
        )
    print(json.dumps({"project": project, "routes": 3}, ensure_ascii=False))


if __name__ == "__main__":
    main()
