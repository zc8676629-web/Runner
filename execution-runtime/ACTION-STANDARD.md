# Runner Action 封装标准 v1

适用范围为 Runner 的所有产品项目。目标：计划通过“动作ID＋本次数据＋明确规则＋独立预期”组合，产品适配各自维护，公共执行代码复用。本文不新增产品需求、测试预期或业务写授权，不表示尚未交付功能可执行。

## 1. 三层分工

| 层次 | 职责 | 维护位置 |
| --- | --- | --- |
| 公共原语 | 原生点击、悬停、拖放、填写、观察、条件等待、状态保存、截图与传输 | runner_core 和既有浏览器worker |
| 产品原子Action | 一个明确业务动作，绑定当前控件和一个机器可观察后置条件 | products/<项目ID>/ |
| 产品业务组合Action | 按顺序引用原子动作或其他组合，提供参数、规则和检查点 | 同一产品模块，定义kind=composite |

执行路线属于计划，不将完整方案、每条用例都封装成不可拆的大动作。能在同一对象顺路验证的用例共用路线，原用例ID与每项原预期独立保留。

## 2. 定义契约

动作注册表声明 `action_contract_version: 1`。每项定义至少包含以下字段：

| 字段 | 要求 |
| --- | --- |
| id / project_id | 稳定ID、明确项目。新业务组合统一 `<项目ID>.<区域>.<意图>`；旧原子ID允许显式legacy_alias兼容。 |
| kind | atomic或composite。 |
| version | 动作修订号；与注册表发布版本分开，可以复用旧修订。发布包固定两者及文件哈希。 |
| business_name | 描述操作及边界，例如“集中填写并核对创建表单，不提交”。 |
| 适用范围 | atomic使用variants、composite使用members中的平台/模式分支；未覆盖分支拒绝。项目、页面与版本依据另外核验。 |
| 参数 | 原子定义声明输入参数；组合必须有按分支的parameter_schema，列properties与required。只接收已声明参数，不自动补造。 |
| preconditions | 明确对象、页面、控件及前置状态。声明供规划审核；机器前提必须由产品观察器、before/guard等落实，文字声明本身不算验证。 |
| success_conditions | 指明成功证据。原子variants.after关联产品当前观察结果；组合保留每个子动作后置条件。 |
| effects | 区分read、页面交互、submit、create、negative_submit等影响；授权由实际展开的动作再次核对，不相信外层描述即可放行。 |
| recovery | 有界等待/重新观察、未知提交先核查、不重放整个组合；不能自动改数据或改预期。 |
| verification | level、来源sources及requires_current_page。历史采集、离线测试、当前控件、完整业务结果分开记。 |
| outputs | 明确返回动作状态、已核验facts/bindings、对象身份、回执和证据路径；不把回执当业务通过。 |

组合追加：parameter_schema、selection_parameters、members。成员写局部id和引用的action，禁止复制原子定位、覆盖guard、扩大授权或传入执行代码。详情模板见 `action-contract.example.json`；模板未启用，不是已接入产品。

## 3. 参数与选择规则

- 全路线共用的主数据放plan.inputs，例如表单名称、数量、日期。单个调用parameters仅在该调用及其子动作中生效，不隐式改写全局主数据；后续提交所依赖的数据必须明确保持一致。
- 原子调用也可使用 `parameters`，但只能传入该 Action 按平台显式 `parameter_schema.properties` 声明并实际引用的业务参数；`input_parameters` 自动索引不授予覆盖权。未知参数、身份/环境/路由、selector、op、effects 等结构字段均拒绝。原子声明沿用 properties/required，省略 type 与 additionalProperties 时分别按 object 与 false 处理；无 parameters 的旧调用保持原行为。`actions show` 可查询声明。
- parameters类型支持string、number、boolean、array、object，数组可声明items；这是一组受支持的类型契约，不宣称实现了完整JSON Schema。number须有限；不强转、不trim、不截断、不自动修正非法边界值。
- 组合source必须指向原用例、测试数据准备或已批准公共规则。成员需要选择时，selections提供exact＋完整名称、order＋first、semantic＋明确criteria，均须source。没有规则不选第一项。
- semantic使用Jev核验当前候选是否符合明确意图，只有一个候选也允许判为不匹配；不能把“唯一存在”当作“符合意图”。exact和本轮明确的order仍直接执行。只有计划明确提供了有来源的顺序兜底，才允许在Jev不确定后使用它；不隐含取第一项。填写既定数据不调用文字模型，普通等待不调用任何模型。
- 内部字段 `_input_overrides`、`_group_id` 只由编译器生成，计划不能提交它们。实例之间参数隔离，不复用旧候选ID、坐标或其他对象数据。
- 组合内数据引用使用`{"$parameter":"字段名"}`；规则引用使用`{"$selection":"规则名"}`；来源引用使用`{"$source":true}`。现有原子输入继续使用`{"$input":"字段名"}`。

## 4. 组合边界与负向测试

优先拆开“填写/选择”和“提交”：正常填写、选择动作可作为准备，后续插入表单或负向检查；提交是独立、有授权、有结果核查的动作。

负向Action单独定义，例如“空选择提交并检查拒绝”，不能套用先补齐选择的正常组合。业务组合不能藏有正常化数据、生成测试输入、随意换候选或替测试修改状态的兜底。

当前实现支持有界递归组合：深度最多8层、展开最多256个原子步骤，循环、重复调用ID、未知/禁用成员与不支持平台拒绝。组合在启动前展开一次，正常运行不再经过模型规划，也不增加逐步消息往返。

### 可选文本列表编排声明

静态 `members` 保持原行为。需要按有序文本列表长度展开时，仍使用 `kind: composite`，
并在 `members.<平台>` 声明4个仅含 `id/action` 的原子依赖。可选的
`list_edit.<平台>` 使用以下纯数据契约（示例为中性字段名）：

```json
{
  "version": 1,
  "before_parameter": "old_json",
  "desired_parameter": "new_json",
  "operations": {
    "observe": {"member": "observe", "parameters": {"list": "expected_json"}},
    "append": {"member": "append", "parameters": {"list": "before_json"}},
    "remove": {"member": "remove", "parameters": {"list": "before_json", "index": "item_index"}},
    "fill": {"member": "fill", "parameters": {"list": "before_json", "index": "item_index", "value": "item_value"}}
  }
}
```

组合 schema 仅声明并必需这两个 string 参数，值是JSON字符串形式的纯文本数组。
每个 operation 将固定角色映射到该成员显式声明的完整参数白名单；列表和值为string，
索引为number，编译生成严格整数。成员必须同产品、atomic、无真实后台写入、风险全为none，
定义与平台 variant 均声明安全 effects；拒绝保存、上传、创建、计费和消息风险。
未知版本、坏映射、禁用成员、身份覆盖和跨产品引用明确拒绝，不接受表达式或代码。

展开顺序固定为核验before、从尾移除多余项、追加空项补足长度、按索引修改不同值、
核验desired。每一步携带精确阶段前态，保留空串、重复项、原顺序和空白，不自动保存。
列表项数与整条路线原子步骤数均不超过 `MAX_STEPS`（256）。运行时沿用同一原子执行链，
不再经Agent逐步规划。source、组、别名、哈希及独立检查点保留；生成局部ID为
`observe-0`、`append-1`、`fill-2` 等“操作角色-步骤序号”，checkpoints只可引用实际生成ID。

## 5. 调用与独立检查点

一个原子调用可以使用 `{"id":"fill-field","action":"example.form.fill"}`。完整示例见 [本地路线](../examples/route.json)。同一组合可通过不同调用 ID 和参数重复使用。

checkpoints按子动作局部ID关联独立预期ID。完整预期仍在case_expectations中，必须保留case_id、id、original、step_id、method和condition。例如组合的子动作 verify 可引用`check.verify`。本轮创建动作固定映射为create-once，以沿用预算和未知提交保护；`submit.create`等调用引用由编译器映射到该键。

文件输入设置后立即创建业务对象的原子 Action 使用 `op: upload`、`after: created`，
并在 effects 同时声明 `creates_object: true` 与 `real_backend_write: true`。
它同样必须使用 `create-once`，单份计划最多一项创建；授权同时消耗创建额度和上传额度，
上传授权不能代替创建授权。文件设置回执只证明已派发，仍须绑定本次创建响应的新对象 ID，
独立回读解析状态与业务归属；超时或结果未知不得重新设置文件来重放创建。

批量提交可能一次创建、更新或删除多个对象。此类动作在 `effects.operation` 声明实际操作，
以 `real_backend_write: true` 和 `operation_units` 声明本次对象数量；展开后的数量须是
1至1000的整数（不接受布尔、字符串或小数），且 `allow_preexisting: false`。
产品适配器还须核对数量与固定输入及逐对象结果一致，不能相信调用方任填数量。
公共账本在派发前原子预留整批额度，额度不足则整批拒绝；未知结果保留全部预留，不重放。
未声明数量的旧动作继续按1计数。多文件一次选择或一次上传提交仍各计一次上传动作，
批量创建对象数量另计，上传额度不能替代逐对象创建额度。

检查点不允许绑定不存在、其他步骤的预期。一个组合完成只表示其子动作已核验，不自动把关联用例、语义预期或未执行检查判PASS。阶段中途uncertain时，组合仍为INCOMPLETE；恢复不重跑已完成子动作。

## 6. 执行与恢复

每个原子动作仍执行：当前观察 → 身份/状态/唯一性核对 → 必要Jev判断 → 原生输入前校验 → 保存派发状态 → 执行 → 后置核查。200ms条件轮询、明确超时及现有重试上限保持。

弹窗遮罩沿用 `click`。产品动作的 `target.selector` 指定实际接收点击的外层，`target.outside_panel` 指定内层弹窗。产品观察器将唯一可见弹窗随接收节点写入票据并在 guard 中核对。公共层在视口内取弹窗外的实时坐标，用 `elementFromPoint` 核对命中的是票据中的同一接收节点，再发送后台原生鼠标点击。无可用点时保留未派发状态，送达未知时先回读产品后置条件。

原生 `hover` 沿用同一目标票据、当前步骤剩余预算和后台 Page，不激活标签或系统窗口；须提供独立后置条件且不能允许既有结果跳过派发。悬停也可能触发页面逻辑，副作用和授权按真实情况声明；回执未知先只读核查，不重复悬停。悬停试验或滚动不代表提示已出现。

原生全屏仍用 `click`，额外声明 `effects.window_display_change: fullscreen`、禁止既有结果跳过，
并以本轮授权的 `window_display_permission` 绑定精确步骤、确认与来源。缺许可在浏览器连接前拒绝。
后台拒绝不代表产品失效，也不能通过JS直接调用全屏或伪造状态绕过。仅当本轮明确允许必要激活时，
许可可含 `activate_pinned_target: true`；公共层验证 `native_display_activation` 能力、原始 pin
和新鲜候选后，经同一连接激活该目标。普通点击不激活，受控子页不能借用该许可。
产品后置须绑定媒体来源和容器，并由公共短时观察器核验真实全屏元素与可信进出事件。
超时、拒绝、其他容器或未知结果不得写成成功；未知先回读，不能自动重放。

原生 `drag` 使用同页一次观察所绑定的不同源、目标票据。普通鼠标拖动沿用 Playwright `dragTo`；源节点或祖先为 `draggable=true` 时，通过已有连接创建短期 CDP 逻辑会话，捕获真实 `dragstart` 的载荷，再发送原生 `dragEnter/dragOver/drop`。不编造产品 MIME 数据，不合成 DOM DragEvent，也不另建浏览器连接。两者各自唯一、可见并在试拖后复核；HTML5 目标自动滚动后再次校验节点、标签、页面与身份。坐标只来自本次已校验节点的实时位置，不是保存的屏幕坐标。

拖动从鼠标按下起按可能已派发处理。超时或未知 drop 不自动重放；动作后的归属、排序和持久化须由产品独立断言，原生回执不等于业务成功。无论成功失败均释放按键、清除本次拖动监听、关闭临时拦截并解除自己的逻辑会话；清理失败返回 `cleanup_required`，Engine 保存回执并阻止后续步骤和自动接续，待核查浏览器状态。不同排序组件的传感器和触发距离可能不同，公共 fixture 验收不等于某一产品页面已验证兼容。

会写入后端的拖动必须像其他业务写入一样声明 `effects.operation`（`create`、`update` 或 `delete`）和 `real_backend_write: true`，并在当前授权范围内取得对应操作额度。派发前预留额度，结果未知也不释放；没有额度时在连接和派发前阻止。不能因为输入方式是拖动就绕开写入授权。

截图先保存问题及身份、异步有界请求；未完成或失败允许缺图，不等待。产品Bug按项目模板生成独立稿，保留首次失败和修复验证。

运行固定完整版本。执行器修复只能在步骤、参数、预期、身份和规则不变时显式迁移，归档原计划与状态；动作组修订号属于版本信息，但改变实际成员、顺序、guard或数据仍视为业务变化并拒绝安全迁移。授权次数不因组合增加或恢复而重置。

## 7. 新产品接入与验收

1. 按ARCHITECTURE.md定义项目配置与产品适配模块，独立保存业务数据、就绪状态、模板和产物。
2. 基于当前页面采集原子定位和成功条件，声明契约；只封装有重复价值、边界明确的业务组合。
3. 验证缺数据、选择缺规则、错对象、参数隔离、负向流程、独立预期、禁用成员、未知提交恢复及截图缺失。
4. 离线通过后冻结注册表、公共核心、产品模块和项目配置，核验哈希。每个项目使用自己的适配器。
5. 当前页面就绪且当轮授权成立时做最小现场验证，按证据启用。配置enabled仅表示可编译，不代表已通过业务验收。


## 8. 按产品和功能组维护导航

产品发现入口为`../action-library/products.json`，每个产品在`products/<产品ID>/index.json`及其`groups/`下维护短索引。先选产品，再按功能组、平台和动作ID查询；未知产品会被拒绝。新产品同时注册受信builder、产品配置及适配器，共用同一核心。短索引不复制可执行定位，真实定义继续由对应产品模块构建。


## 9. 文件与视频上传 Action

上传复用公共 `upload` 操作，不在产品模块中把大文件转换为 Base64 或另建浏览器连接。步骤固定 `upload.files` 的本机绝对路径、字节数及 SHA-256，通过已有 worker 的原生文件输入接口执行；产品观察器提供当前文件输入候选和独立后置条件。用 `runner.py files prepare` 提前准备本机文件信息；产品 Action 可通过 `"upload": {"$input": "upload_spec"}` 引用该对象。一次动作允许 1～32 个文件和 0 字节负向输入，单次文件设置时限 `upload.timeout_ms` 默认 30000 毫秒、范围 100～60000 毫秒；整个上传／解析的等待使用步骤自己的总时限。

设置文件可能直接触发服务端上传，`effects` 和当前授权要包含实际副作用。设置文件、网站接收、解析完成、后续可用分别核查；接口回执不替代产品后置条件和独立用例预期。多文件要求真实控件支持 `multiple`，隐藏文件输入可以由明确候选绑定，禁用控件不能执行。

通过 `--authorization` 传入的独立授权文件显式提供 `upload_limit`，其值等于展开后的上传步骤数；该文件的 `operation_grant` 指向本地操作授权文件，其中 `limits.upload` 覆盖本计划并受剩余额度约束。这些是授权字段，不写进计划。一次多文件动作仍计一次上传，不按文件数替代步骤计数；没有上传的旧计划不因新增能力而被要求补上传额度。

上传身份和文件指纹随任务固定，派发前保存记录；未知送达只核查原对象，不重复设置文件。文件类型、大小与数量的反向测试保持原输入，不能让底层依据页面 `accept` 属性提前过滤并冒充页面拒绝。接入示例及现场检查见 [文件上传接入](../docs/Agent指南/文件上传接入.md)。

网站保留原文件并提供“重新上传”按钮时，仍以原生 `click` 执行，禁止用重新设置文件替代按钮。此类步骤显式声明 `effects.uploads_file: true`、`effects.real_backend_write: true`、主操作 `create` 或 `update`，并固定同样的 `upload.files`；禁止 `allow_preexisting` 或页面交接。公共层在点击前重新核对本地文件，并在一次账本事务中同时预留主操作和上传额度，缺任一额度均不派发。`upload_limit` 同时计入普通上传及这些声明过的点击。产品须证明上次上传明确失败且未创建、页面仍保留同一 File 及其摘要，并核查本次请求和新对象；未知结果不能进入重试。公共层校验本地文件不代表网页缓存的 File 已验证。

## 10. 原生下载 Action

下载使用现有连接的原生 `click`，并声明 `download`：`version: 1`、
`mechanism: fetch_blob_anchor`、`filename_policy: site`、本机绝对路径 `directory` 和
`files`。目录属于运行输入，只能留在本机运行材料。每个文件固定 `source_url` 和
`expected_bytes`，可额外固定 `sha256`；不指定 `suggested_filename` 时，以本次站点
锚点实际名称为准。不得通过声明覆盖 Chrome 下载目录、文件名或策略。

动态打包下载使用空 `files` 和 `response_binding`，固定同源 POST 地址、原样请求体、
成功状态与响应字段路径，绑定返回的下载地址、文件名及字节数。打包接口产生后端写入时，
必须声明 `real_backend_write: true` 和真实操作类型，取得相应授权额度；不能因按钮叫下载
就视作只读。单选直接下载与多选创建 ZIP 应分别建模。

公共 `runner_core/downloads.py` 在派发前保存意图和目录基线，通过同一 pin 的短期
fetch/Blob/锚点追踪核对来源，保留站点文件名和 Chrome 原生重名后缀。后置验证同时要求
产品业务条件、来源与 Blob 字节一致、目录中的真实新文件稳定并通过字节数及 SHA256
检查；旧文件、歧义、符号链接不能作为成功证据。运行必须提供持久化 `run_dir`。

回执未知时仅核查已记录意图和文件，不自动重新点击。已派发但文件缺失也不自动重放。
追踪只作用于本步骤的后台页面，不接管文件选择器；错误来源或弹页兜底会明确失败。
报告区分下载落盘、CLI 完整解码、GUI 打开及用户手动选择文件，不能相互替代。
