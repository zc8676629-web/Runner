# Runner

Runner 是一个本地浏览器测试框架。把页面操作定义为 Action 后，可以将 Action 编译成固定版本的测试路线，交给后台浏览器服务执行。测试工作台用于管理项目、用例、批次和缺陷草稿，独立看板用于查看队列进度。

## 快速开始

准备 Python 3.12 或以上、Node.js 20.19 或以上的受支持版本和 [uv](https://docs.astral.sh/uv/)。在仓库根目录运行：

```sh
python3 runner.py setup --check
python3 runner.py setup --apply
python3 runner.py configure
python3 runner.py actions products
python3 runner.py actions prepare --spec examples/route.json
```

最后一条命令离线编译两步示例。示例只使用本机的静态 HTML 表单。模型凭据仅用于需要模型判断的路线，示例编译和固定浏览器操作可以直接运行。

## 启动工作台和看板

```sh
python3 runner.py workbench setup
python3 runner.py workbench serve
```

工作台默认监听 `127.0.0.1:8766`，首次启动时项目列表为空。可选运行 `python3 runner.py workbench mcp-setup` 安装工作台 MCP 依赖，再用 `python3 runner.py workbench mcp` 从标准输入输出接入。运行 `python3 runner.py dashboard` 可查看独立队列看板，两个 Web 服务默认只绑定本机。

## 在工作台运行测试

在「测试用例」导入或编辑自己的用例。将已编译的路线通过 `workbench test-set-add` 加入项目测试集后，可绑定最多三个浏览器标签。点击「入队」后，路线在空闲标签上自动执行。「测试报告」可直接用本地用例和缺陷生成报告，绑定 Gitee 后可使用该项目的远端缺陷数据。

新用户可跟着 [工作台示例](examples/README.md#从工作台体验三标签执行和报告) 走通三标签、入队和报告。

## 运行本地浏览器示例

按照 [本地表单示例](examples/README.md) 执行编译好的路线。也可运行 `python3 runner.py verify-browser --full-worker --output local/browser-verification`，在独立的无界面 Chrome 中验证后台服务和原生浏览器操作。需要连接自己的 Chrome 时，先检查 `python3 runner.py browser status`，再按 [浏览器与扩展说明](execution-runtime/ARCHITECTURE.md) 绑定明确目标。

## 源码入口

| 目录 | 用途 |
| --- | --- |
| [execution-runtime](execution-runtime/ARCHITECTURE.md) | 公共执行引擎、浏览器 worker、计划冻结、队列、等待、恢复和证据 |
| [Action 定义](execution-runtime/ACTION-STANDARD.md) | 适配器、Action 注册和计划编译 |
| [tools/workbench](tools/workbench) 和 [tools/workbench_ui](tools/workbench_ui) | FastAPI 服务、SQLite 工作台、可选 MCP，以及 Vue 前端 |
| [tools/dashboard_ui](tools/dashboard_ui) | 独立执行看板 |
| [skills](skills) | 接入和执行的 Agent 指南 |
| [vendor/jev-ultrafast](vendor/jev-ultrafast) | 可选模型和判断客户端 |

本机配置、冻结副本、运行记录和工作台数据进入 Git 忽略的目录。提交前运行 `python3 tools/check_repository.py --staged`，回归命令见 [维护与验证](execution-runtime/ARCHITECTURE.md#维护与验证)。
