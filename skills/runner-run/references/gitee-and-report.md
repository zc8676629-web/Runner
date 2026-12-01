# Gitee上下文、提交与测试报告

本文件相对已定位的Runner根引用项目资料。用 `runner.py gitee --help` 核对当前支持的命令。接收方企业、接口、项目、父项、字段和Token由本人配置，分享包不携带发送方账号信息。

## 1. 配置分层

Gitee可选。未配置时正常继续Runner执行、本地Bug清单和具备输入条件的本地报告，不因此卡住浏览器路线。需要远端上下文或提交时，Agent引导接收方在本机安全配置，禁止把Token贴进聊天。

统一 `runner.py gitee`已实现有限HTTP契约适配：check、GET读取、批准后的单次POST以及GET回查。API地址/schema由接收方核查，不猜企业路径。当前没有图片上传封装，不承诺真实企业端到端已验证。

## 2. 先只读核查

```sh
python3 runner.py gitee --config local/gitee.json --check
python3 runner.py gitee --config local/gitee.json --read read-context --output local/gitee/context.json
```

operation名称来自接收方配置，示例名称只是占位。check零网络、不读取Token内容；read使用本人凭据发送GET。按稳定ID匹配，配置有界分页与结束条件，全部成功后才替换输出。失败保留旧成功文件，缺失不能当空集合覆盖结果。

不打印认证头、Token或提供方错误正文。配置只允许显式HTTPS源，拒绝重定向；真实接口/字段不明先核查，不调用旧脚本试写。

## 3. 当前批准稿

本地 `runner.py bugs append` 保存独立的技术原稿和参考稿，再追加集中清单。读者审核工作台的参考稿或人工保存版本，技术原稿供排查。需要交付审核内容时按用户要求展示标题、正文和必要字段，不自动打开文件预览。

以用户最新保存稿为准，冻结原始payload、实际请求Body、SHA256、项目/父项、负责人、优先级及有效授权来源。普通Bug未指定负责人/优先级时集中询问；优化项仅采用当前项目已明确的默认规则，不继承发送方私人偏好。

当前规则要求二次确认时完成后再写。JSON里的confirmed字段只是记录，不能代替真实确认。授权绑定本次目标/内容/数量，旧会话次数不迁移。

## 4. 图片和单次提交

图片上传未封装。可以保留本地MD和图片等待交接，或在已有可靠且单独授权的上传接口下先取得稳定图片URL；不把本地路径提交到远端，不借通用POST绕过图片契约核查。

批准后提交：

```sh
python3 runner.py gitee --config local/gitee.json \
  --submit create-approved-bug \
  --payload local/approved/bug001.json \
  --approval local/approved/bug001-approval.json \
  --journal local/submissions/bug001.json
```

工具核对原payload与映射后Body双哈希、精确目标和独立journal，发送前持久记录，单次发送后GET回读配置字段。任何已存在journal都不重发POST；修改正文或目标要重新审核。

未知提交只核查：

```sh
python3 runner.py gitee --config local/gitee.json \
  --reconcile create-approved-bug --journal local/submissions/bug001.json
```

不换journal、不清状态、不自动重建或删除。远端状态“已修复”不替代现场复验。

## 5. 本地报告

报告输入来自本批实际用例/独立结果、已确认范围与周期、Bug和待优化项上下文及相同版本产物。通过数不能从Bug数反推。

若宿主已有 `test-report-generator`，按其真实格式和只读采集接口生成；它是可选扩展，未安装时先交付本地用例结果、对象索引与Bug清单，不伪装模板已存在。Gitee未配置时报告说明来源为本地，不虚构远端单号/链接。

报告文件、配套邮件文案与邮件发送分别处理，不自动发邮件、不虚构附件、不打开文件预览。

## 6. 交付清单

1. 本批对象名称、平台、模式、URL、ID与版本来源
2. 每例完整原预期覆盖、真实结果和未执行原因
3. 文稿/PPT审核范围、原始产物、版本配对和证据
4. 独立MD、集中清单、风险/优化与删除线撤回项
5. 实际已提交链接、待审核/未配置/未授权项分别列出
6. 测试报告和后续最小恢复条件，本批结束不追加无关增强
