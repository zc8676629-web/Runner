# Runner 接入位置

Runner 根目录下的 `execution-runtime/ARCHITECTURE.md` 说明维护入口、注册位置与浏览器绑定。以 `products/example/` 中的本地表单为最小结构。

先运行 `python3 runner.py setup --check` 和 `python3 runner.py browser status`。如果需要真实连接，只在已获准的 Chrome 里启动一次，绑定明确目标，保留其他页面和原生文件选择与下载能力。MCP 可用于定位和观察，持续运行由 Runner 的常驻 worker 负责。

使用不同产品的独立配置、来源索引、冻结版本及队列。固定源码和 Action 后离线编译并核对实际计划，现场验证中再检查身份、派发和后置条件。
