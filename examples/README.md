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

## 从工作台体验三标签执行和报告

完成仓库的首次配置后，另开终端运行：

```sh
python3 runner.py workbench setup
python3 examples/prepare_workbench.py
python3 runner.py workbench serve
```

示例脚本会新建一个示例项目并准备三条待入队路线。启动表单服务器后，在启用了 CDP 的 Chrome 中打开三个 `http://127.0.0.1:8765/index.html` 标签。首次准备 Chrome 时，可在 macOS 从仓库根目录用独立浏览器数据目录启动。其他系统把命令中的 Chrome 路径换成本机可执行文件。已有本机 CDP 地址时，可用 `runner.py configure --cdp <地址>` 配置后复用。 [Chrome 远程调试说明](https://developer.chrome.com/blog/remote-debugging-port)

```sh
"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
  --remote-debugging-port=9222 --user-data-dir="$PWD/local/example-chrome" \
  http://127.0.0.1:8765/index.html
```

进入工作台的「Runner 本地表单示例 → 测试执行」，连接浏览器，在「选择标签」勾选三个页面并确认。进入「测试集」，给需要运行的路线点击「入队」。有空闲的已绑定标签时，Runner 自动派发。

在「测试报告 → 报告配置」填写范围和周期，可以选择从用例或执行批次取数。点击「生成测试报告」并确认。没有配置 Gitee 时，报告使用当前项目已保存的本地缺陷和截图。绑定 Gitee 后，报告可以读取该项目的最新缺陷和可选的待优化项。

真实站点通过 [适配器接入](../execution-runtime/ARCHITECTURE.md#接入自己的产品)。项目、用例、准备的路线、报告和实际执行记录都保存在本机。
