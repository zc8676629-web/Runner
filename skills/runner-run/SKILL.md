---
name: runner-run
description: 用现有 Runner 和已接入产品的 Action 执行测试、处理阻塞并记录独立用例结果。
---

# 运行 Runner

定位包含 `runner.py` 与 `execution-runtime/` 的项目根，已安装的 Skill 可以先核对同目录下的 `project-location.json`。确认项目、当前测试环境、授权、原预期和既有运行状态。

按 [计划与连续执行](references/planning-and-execution.md) 查询当前产品 Action，冻结路线并关联工作台。只复用明确绑定的浏览器目标。日常 Chrome 的连接由使用者授权，后台运行须保留原生文件选择与下载能力。

按 [审核与证据](references/review-and-evidence.md) 独立处理每个用例结果和阻塞。涉及外部缺陷系统时阅读 [Gitee 与报告](references/gitee-and-report.md)。
