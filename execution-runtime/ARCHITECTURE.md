# Runner 架构

`runner.py` 提供统一命令入口。`runner_core/` 负责编译计划、固定代码版本、调度队列、等待、恢复和记录证据。浏览器 worker 负责连接、目标绑定、观察、原生操作、截图和下载。工作台 HTTP 服务、本地 MCP 和命令行共用同一份项目与缺陷存储。

## 浏览器连接

Chrome 通过 CDP 连接。先用 `python3 runner.py browser status` 查看已有连接，确实需要连接时运行 `python3 runner.py browser start`。如 Chrome 提示确认，请确认当次连接。打开自己的测试页后，用 `python3 runner.py browser pin --target-id <target-id>` 绑定明确的目标。也可以用 `--url` 绑定唯一的完整 URL。已关闭的目标需要重新核对，后台 worker 不自动改绑同站点的其他页面。

工作台和运行看板默认只监听回环地址。Chrome 控制端点需由使用者提供，避免把 CDP 或工作台端口暴露到网络。浏览器 worker 尽量在后台完成操作，下载沿用 Chrome 用户配置。独立 WebKit 的配置由 `browser configure-webkit --help` 给出。

## 接入自己的产品

1. 以 `products/example/` 为最小结构，为自己的站点实现适配器、页面观察器和 Action builder。把域名、允许的环境和相对目录写入 `projects/<id>/project.json`。配置文件不存浏览器连接、凭据或真实账号。
2. 在 `runner_core/projects.py` 登记 Adapter，在 `tools/actions.py` 登记受信 builder。若需自定义准备和就绪检查，可登记 planning 模块。产品发现入口为 `action-library/products.json`，索引及短分组表放在各自的产品目录。
3. 查询 `actions --product <id> groups`，先编译并冻结测试路线，再对只读操作和有副作用的操作分别验收。现场授权、每个用例的真实预期和测试结果独立记录。
4. 产品特有的导航和恢复通过 Adapter 钩子提供。允许读取既有对象的路线也要先确认目标、环境和原标签页，站点受控导航可实现 `switch_existing_reference` 与 `recover_current_reference_identity`。

若需要把测试用例与执行证据关联，可参考 [用例证据契约](CASE-EVIDENCE.md)。

## 维护与验证

```sh
python3 runner.py workbench setup
npm run check:workbench
vendor/jev-ultrafast/.venv/bin/python tools/run_offline_checks.py
python3 tools/check_repository.py --staged
```

回归使用合成页面、临时目录和隔离的无界面浏览器。私有站点的验证应由各适配器的维护者在授权环境中执行。
