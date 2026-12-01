---
name: runner-set-up
description: 为 Runner 新接入测试站点，或在站点改版后维护产品适配器和 Action。
---

# 接入 Runner

先定位同时包含 `runner.py` 与 `execution-runtime/` 的目录。安装到宿主的副本以旁边的 `project-location.json` 为定位辅助。按 [接入说明](references/runner-integration.md) 核对现有配置与连接，避免重复启动浏览器。

在已授权的环境采集当前页面实际状态。记录可访问入口、稳定定位、前置条件、后置条件和副作用。提交、上传、删除、通知和计费等操作需有对应的本轮授权。浏览器控制复用当前明确绑定的标签页，保留使用者的已有连接和正常下载。

把站点逻辑放在产品适配器，通用等待、原生操作和证据复用公共核心。按照 [Action 设计](references/discovery-and-actions.md) 先用合成测试回归，再核对当前站点和运行版本的可用范围。
