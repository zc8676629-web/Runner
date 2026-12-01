# 本地表单示例

这条路线等待示例字段出现，再使用原生操作填写固定文本并回读字段值。它只操作本地表单，不提交数据。

在仓库根目录完成 `runner.py setup --apply` 和 `runner.py configure` 后，启动表单：

```sh
python3 -m http.server 8765 --bind 127.0.0.1 --directory examples
```

按 [浏览器连接说明](../execution-runtime/ARCHITECTURE.md#浏览器连接)，将 Runner 绑定到 `http://127.0.0.1:8765/index.html`。确认当前允许 Runner 填写该输入框，再在另一个终端执行：

```sh
python3 runner.py actions prepare --spec examples/route.json --output local/sample-plan
python3 - <<'PY'
import json
import sys
from pathlib import Path

sys.path.insert(0, "execution-runtime")
from runner_core.engine import digest

output = Path("local/sample-plan")
plan = json.loads((output / "plan.json").read_text())
authorization = {
    "project_id": "example",
    "confirmed": True,
    "plan_hash": digest(plan),
    "run_dir": str((output / "run").resolve()),
    "create_limit": 0,
    "ppt_limit": 0,
}
(output / "authorization.json").write_text(json.dumps(authorization))
PY
python3 local/sample-plan/release/run.py \
  --plan local/sample-plan/plan.json \
  --run-dir local/sample-plan/run \
  --authorization local/sample-plan/authorization.json \
  --session-file local/browser-session.json
```

完成后可在 `local/sample-plan/run/result.json` 查看状态。再次准备时使用新的输出目录。
