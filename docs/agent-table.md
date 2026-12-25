# Clonoth Agent Team：Table 首版与设计记录

2026-12-21 · 首版源码已实现。以下先说明实际行为，后文保留讨论过程和研究资料。

**Table 是一组 Agent 共用的聊天与协作平台，主要负责监控和调度成员之间的消息。** 它记录公屏发言、回复和固定消息，识别 `@` 的接收人，跟踪消息是否送达以及相关工作是否结束，决定下一条通知何时发给谁。成员自行决定怎么解决问题。Supervisor 负责投递和调度 Task，Engine 负责执行。

**首版不引入通用编排系统、SQL 或独立的 Agent 运行时。** 不同成员可以并行工作，同一成员始终使用一个连续的 Session，不为新消息创建并行分支。

## 使用方式

具有委派权限的节点可以调用 `spawn_table`，例如：

```json
{"name":"压缩流程复核","objective":"核对上下文压缩的输入边界，提交可复查的依据。只读调查，不修改文件。","count":2}
```

发布者可以继续工作或结束当前 Task。Table 异步提交结果。创建请求返回的 `id` 用于后续 `manage_table` 操作。六个工具的可选参数均可省略或填 `null`。空字符串、空数组和 `0` 不等同于 `null`，例如 `table_result` 传入空字符串和当前版本号会清空正文。

| 工具 | 调用者及用法 |
|---|---|
| `spawn_table` | 发布者提供 `objective`。非空 `members`（例如 `[{"name":"A"},{"name":"B","node":"reviewer"}]`）优先，忽略 `count`。`members` 省略、为 `null` 或 `[]` 时按 `count` 创建，默认 3 人。自定义节点须是发布者允许委派的 AI 节点。 |
| `manage_table` | 发布者用 `action=list` 查看自己的 Table，其余操作 `status`、`message`、`pause`、`resume`、`cancel` 需指定 `table_id`。`message` 另需 `text`，可传 `mentions:["B"]` 立即联系 B；省略或留空只发公屏，不广播。 |
| `table_read` | 成员查看本桌公屏、固定消息编号、成员、分工和当前阶段。默认从该成员上次阅读位置增量返回；`after=0` 从头回看，显式回看不使游标倒退。`limit` 默认 50，最大 200。发布者查看状态不改变成员游标。 |
| `table_post` | `{"text":"请核对实验结果","mentions":["B"],"reply_to":3}`。仅 `mentions` 触发定向投递，文本中的 `@B` 不触发。单独传 `{"pin":3}` 或 `{"unpin":3}` 固定或取消固定。 |
| `table_todo` | `action` 支持 `list`、`create`、`claim`、`update`、`release`、`complete`。创建需 `title`，修改已有事项需 `id`。可指定 `depends_on` 和 `note`。完成前需本人认领且依赖已完成。 |
| `table_result` | 默认 `document=result`，仅此文档回传发布者；过程记录用 `document=notes`。不带编辑内容即读取。写入需带本文件的 `revision`，三选一：`text` 全文替换、`append` 追加、`search` 与 `replace` 唯一精确替换。允许空替换删除指定段落。冲突时重读合并。 |

成员工具按当前执行身份确定发言者和所属 Table，不接受任意目标 Session。成员可在授权范围内继续创建 Worker 或子 Table。桌内成员使用[默认成员节点](../engine/builtin/nodes/agent_table.member.yaml)时，共用一份协作规则，不为每个发言位置分别生成提示词。

默认成员使用编程、资料查询和协作工具白名单，不注入技能与记忆；自定义节点按其自身配置执行。任务指令由引擎作为用户消息追加，不在系统提示词中重复插入 `{{instruction}}`。需要动态提示时，沿用节点 `# %%DYNAMIC%%` 分隔符，将动态内容放在其后，保持系统前缀固定。

### 定向消息和未读数

`table_post` 和发布者的 `manage_table(action=message)` 都只向 `mentions` 指定的成员投递。讨论、工作、复核阶段均不等当前发言结束。暂停期间的提及在恢复后投递。普通发言、正文里的 `@`、回复和固定操作都不会唤醒成员。

`table_read`、`table_post`、`table_todo`、`table_result` 的结果包含当前成员的 `unread`。它是该成员阅读位置之后的公屏消息数，不计本人的发言和直接提及本人的消息。其他成员之间的对话也可按需查看。只有 `table_read` 推进阅读位置，分页后返回剩余数，重试和回看不使游标倒退。无需轮询，未读数变化不会注入新消息。

### 团队用量

`manage_table(action=status)` 展示根桌汇总 `usage`、各成员 `member_usage` 和每个执行任务首个有用量响应的合计 `first_request_usage`。各项中的 `cached_prompt_tokens / prompt_tokens` 是输入缓存命中率，`charged` 保留为未缓存输入加输出的统计值，不等同于账单。子桌和派生会话计入根桌，同一发布者的独立根桌分开统计。缺失缓存量按零命中计算，没有用量或上报失败的响应不计入。

用量只在响应后上报，不在请求前检查、不提醒或暂停。现有暂停桌仍由发布者手动恢复，旧的额度字段不再生效。

### Web 团队面板

侧栏列出进行中、暂停的 Table，子团队随创建它的成员所在分组展开。聊天区每个根团队只占一行，子团队数包含所有进行中或暂停的后代，待办进度仍是根团队自己的。点击团队名称或进度行打开右侧面板，点击成员查看只读执行记录。已结束团队保留在会话顶部的“团队”入口，也可展开历史中的 `spawn_table`、`manage_table` 工具卡片重新打开。团队分组脚本未加载时，子会话按常规方式显示，成员仍不可直接收信。

- **概览**：目标、阶段、轮次、当前发言位置、成员、共享待办及上下级团队。可暂停、恢复、取消。取消需确认，也会取消尚未结束的子团队。
- **公屏**：按页查看发言、定位置顶消息、以发布者身份发言。选择成员才会通知，正文中单独输入 `@B` 不算提及。查看公屏不改变任何成员的 `read_after`。
- **文档和用量**：查看交付文档、工作笔记及各自的修订版本；用量按根桌汇总，首请求与全量分开统计。终态团队只读。

插件使用 Web 管理员认证，以下路径均以 `/v1/plugins/agent_table` 为前缀，`session_id` 为根桌发布者会话。服务端按会话代次、成员归属链和根桌标识筛选，不能通过更换 `table_id` 访问其他会话的团队。普通会话输入与模型工具身份校验不变。

| 请求 | 说明 |
|---|---|
| `GET /tables?session_id=…` | 按创建时间倒序返回摘要。`root_id` 是根团队 ID，`parent_id` 和 `parent_member_id` 分别为直接上级团队 ID 和创建者的成员会话 ID，根团队的这两项为空。 |
| `GET /tables/{table_id}?session_id=…&after=0&limit=100` | 详情和公屏分页；`after` 为已读到的消息编号，`limit` 最大 200，`has_more` 表示是否还有后续消息。 |
| `POST /tables/{table_id}?session_id=…` | JSON 请求体含 `action`（`message`、`pause`、`resume`、`cancel`）与 `request_id`。发言另传 `text`、可选 `mentions` 数组。同一操作重试应沿用原请求编号。 |

### 文件与限制

每桌的 `data/tables/<table_id>/` 下按需创建 `table.json`（成员、进度、游标和用量）、`messages.jsonl`（追加的公屏记录）、`todos.json`（共享待办）、`notes.md`（过程笔记）、`result.md`（交付文档）。两份文档独立计版本。成员上下文仍由 ConversationStore 保存。共享文件由 Supervisor 写入，成员不直接修改这些文件。

首版每桌 1–8 人，最多嵌套 3 层，同一根发布者的活动或暂停团队合计最多 32 个成员。每桌最多 3 轮工作和复核、96 次成员输入。这些是防止重复执行的限制，不是 Token 预算。暂停停止自动推进，不中断已开始的推理；取消会停止成员及所创建的子 Table。执行失败、结果无法确认或输入数达到上限时，调度可能暂停，请通过 `manage_table` 的 `status` 检查 `error`，不要把异常当作完成。

实现入口：[插件注册](../engine/builtin/agent_table/__init__.py)、[协作调度](../engine/builtin/agent_table/service.py)、[文件存储](../engine/builtin/agent_table/store.py)、[工具](../engine/builtin/agent_table/tools.py)、[路由](../engine/builtin/agent_table/routes.py)。

## 1. 已明确的概念和边界

### Agent 的连续性由上下文决定

- Node 是可复用的配置，定义模型、提示词、工具和权限等。同一个 Node 可以在多个 Session 中工作。
- Agent 指能够延续自己上下文的个体。可以理解为 Session 加当前 Node；识别同一成员时，关键是连续的逻辑 Session，而不是 Node 名称或当前 Task ID。
- Task 是一次执行。执行结束就释放执行资源，Session 仍保留上下文，供下一条消息使用。压缩历史或切换 Node 不必改变成员身份。
- 从相同历史 fork 出两个独立 Session，此后就是两个成员。主会话的临时入口分支最终合并回原会话，不因此多出一个成员。
- Table 是共同工作的空间，不是另一个负责管理成员的模型。成员名用于本桌寻址，例如 `@B`；具体执行仍由现有 Session、Task 和 Engine 承担。没有必要先建立另一套 Agent 运行时。

### 消息发给 Session，执行交给 Task

以并行工作时 A 在公屏发出 `@B 请核对第二组实验` 为例：

```text
A 发言 → Table 记录原文、作者和提及对象 → 解析本桌 B 对应的 Session
                                              ↓
                               Supervisor 向该 Session 投递
                               ├─ 有可承接的 Task → 追加 preempt 消息
                               └─ 无可承接的 Task → 在原 Session 创建新 Task
```

`preempt` 在这里表示追加输入，供成员在适当的执行边界处理，不是取消对方的工作。两条路径都保留实际发送者和消息来源，平级消息不是用户指令。B 的回复也可以留在公屏，只有需要 A 处理时才定向联系 A。

**空闲就是当前没有活跃 Task。** 不为等待下一条消息保留挂起的 Task，不占用 Engine 执行名额，也不需要模型轮询、调用休眠工具或由 Table 维护另一套成员运行状态。正在等待工具、审批或下级返回的工作仍须按实际执行情况判断，不能只看有没有 `running` 的 Task。

### 委派有上下级，桌内没有上下级

```text
主 Agent S0
├── Worker W0
└── Table A（发布者 S0）
    ├── A1
    ├── A2
    │   ├── Worker W1
    │   └── Table B（发布者 A2）
    │       ├── B1
    │       └── B2
    └── A3
```

A2 是 Table A 的普通成员，也是 Table B 的上级。它创建 B 与 S0 创建 A 的含义相同，**不需要以成员身份加入 B**。这不是同一个成员跨桌参加讨论。第一位发言者、任务提出者和结果文档起草者都不因此获得管理其他成员的权限。

- **Worker**：上级向个人委派具体工作，结果回到调用者。适合已经拆分清楚的任务。
- **Table**：上级向团队提出目标，分工可选。成员可以自行调查、协商、认领、互相请求协助和复核。
- **子 Table**：成员名单、发言顺序、共享 Todo、留言板、固定消息及结果文档独立。A1 不能在 A 桌通过 `@B1` 联系 B 桌成员。B 桌成果先交给 A2，由 A2 判断向 A 桌提交哪些内容。
- 上级发布的任务、限制和验收要求必须和成员自己制定的计划分开保存。修改共享 Todo、固定帖子或形成一致意见，都不等于改变上级授权。

这里的隔离指协作状态与通信范围，不是文件系统沙箱。成员继承发布者的工作区。初始 `context_mode` 默认为 `fresh`；显式选择 `fork` 只在创建时复制一次发布者的会话历史，可能带入上级讨论材料。之后两种模式均使用持久的成员 Session，投递时 `use_branch=false`。

## 2. 默认流程

首版依次发言，允许边讨论边认领。全部成员发言结束后并行工作。讨论和复核时，仅在当前成员本轮未主动发言时公开 `finish`，置顶和其他成员发言不影响此规则；工作阶段的 `finish` 只结束本轮执行。

```text
上级发布任务（可不分工）
    ↓
顺序讨论：必要调查、拆分、补充、提出异议、认领
    ↓ 所有成员已发言或明确跳过
并行执行：工作、交流、提交证据、按需继续认领
    ↓ 没有可继续的工作，且没有仍需等待的结果
顺序复核：对照原始任务，共同整理结果文档
    ├── 发现新的必要工作 → 返回并行执行
    ├── 缺少条件或需要上级决定 → 提交已有成果与受阻原因
    └── 没有必要的遗漏 → 将结果文档提交给直接上级
```

### 2.1 顺序讨论与认领

Table 依次向成员 Session 发送发言通知。轮到谁才为谁安排本次发言，不提前创建一批等待发言的 Task。一次发言可以包含多次模型请求和必要的只读调查。建议沿用 `finish` 结束本次发言，由 Table 收到结果后通知下一位，不把每次发言都回传上级。

**第一位发言者的提示示例**

> 你是 A，当前是初始讨论，第 1/4 位发言者。请阅读上级任务，做必要调查，将初步工作划分写入共享 Todo，在公屏说明依据和未确定的问题。你可以认领适合自己的工作，但暂不开始正式实施。发言结束后交给下一位成员。你不是其他成员的上级。

**后续发言者的提示示例**

> 你是 C，当前是初始讨论，第 3/4 位发言者。请阅读原始任务、已有发言和共享 Todo。补充遗漏、指出冲突或提出其他方案，可以认领工作并说明依赖。没有补充时可以跳过。结束发言不代表退出团队。

讨论过三种选择：

| 选择 | 好处 | 代价 |
|---|---|---|
| 全员发言后，再按顺序认领 | 所有人都看到完整计划 | 多一轮串行等待和推理 |
| 每人发言、认领后立即执行 | 第一项工作可以更早开始 | 后续意见可能改变分工，造成返工或写入冲突 |
| 发言时可认领，全员说完再并行开始 | 不额外开一轮认领，保留修改计划的机会 | 执行前必须让先发言的成员看到后续变更 |

**首版采用第三种。** 第一位成员提出的是草案。遇到他人已认领事项需要拆分、移交或取消时，应说明理由并协调，不允许借编辑计划强制指挥同级。开始执行时按最终任务板核对归属和依赖；没有分工的成员可以认领剩余事项或结束本次执行。

### 2.2 并行执行与消息调度

讨论结束后，Table 向有工作可做的成员分别发送执行通知。成员在各自原有的 Session 中并行工作，可以随时在公屏交流。完成一项工作后，提交结果和依据，检查定向请求及可认领事项。没有可继续的工作就结束当前 Task。

例：A 核查压缩流程，B 研究其他框架，C 设计实验，D 分析缓存成本。A 发现输入存在长度限制，在公屏 `@C` 请其增加旧摘要样本。C 可以在当前工具结束后调整实验，不需要全员重新开会。比较结果的任务依赖 A、B、C、D 的材料，条件满足后只需安排一位成员继续。

**公屏可见不等于每个成员都要推理。** `@` 是发给指定成员的输入，其他成员可以查看原帖。以下是不同消息的处理方式：

| 情况 | 建议处理 |
|---|---|
| 公屏发言 | 全桌可查，不逐条广播到每个模型上下文 |
| 回复或固定帖子 | 保留原帖关联；参与者下次执行可查看，不自动启动全员 |
| `@成员` | 按本桌成员名投递给目标 Session：有可承接的 Task 就追加 preempt，否则新建 Task |
| 轮到发言、开始工作或复核 | Table 发送本轮通知，沿用成员的原 Session |
| Todo 发生变化 | 只更新共享工作记录，不因每次变化启动推理。依赖满足后不自动启动负责人 |
| Worker、子 Table 或后台工具返回 | 回到实际委派者；不是用户消息，不自动广播到整桌 |

例如 A2 委派子 Table B 后，可以先结束当前 Task。B 的结果返回时，如果 A2 正在处理其他工作，就向可承接的 Task 追加消息；否则在 A2 的 Session 中开始下一次 Task。Table A 仍应把 B 尚未返回的必要成果计入未完成工作。若所有成员都没有活跃 Task，也没有会返回的结果，却仍有必要工作相互依赖，则需要协调或报告受阻。

### 2.3 复核、结果文档与上交

**无人工作不等于已完成；所有公共消息已读也不是结束条件。** 建议只检查必要工作、明确要求回复的请求、仍在执行或等待返回的下级任务、后台工具、审批，以及已经排队但尚未送达的工作。普通讨论、重复确认和致谢不阻止结束。

进入复核后，可以由第一位成员起草一份结果文档，后续成员按顺序核对原始要求、修订错误、补充证据或保留异议。无新增意见时允许跳过。无需每个成员重述全部过程，也不必为了汇总再设一位固定领导。

结果文档建议包括：原始任务与验收要求、实际完成的工作、证据和产物位置、尚未验证的结论、不同意见、受阻原因及需要上级决定的问题。

讨论和复核中的定向消息立即投递给被提及者，不代替正式发言。调度器等待相关任务完成后再推进发言或提交。复核后仍有未完成的 Todo 时，再安排一轮并行工作和复核。达到轮次上限仍有未完成事项，或未提供结果文档，则以 `blocked` 返回，不能报告成功。提交使用稳定的投递标识。

三种完成应分开判断：**Task 完成**只表示本次执行结束；**Todo 完成**表示一项工作已完成；**Table 完成**表示团队已结束本次委派并向直接上级提交结果。提交结果也沿用目标 Session 的消息投递规则，上级无需保留原 Task 等待。

上级负责验收。Table 的完成声明、Todo 全部完成、成员一致同意，都不能替代已有 Goal 的独立验收。

## 3. Table 需要记住什么

下表描述信息归属，并非要求为每项新建类、文件或服务。

| 归属 | 内容 |
|---|---|
| 委派记录 | 原始任务、直接发布者的逻辑 Session、明确提供的材料、授权限制与返回位置 |
| 成员关系 | 桌内名称与独立 Session 的对应关系；执行状态从 Supervisor 查询，不重复保存 |
| 消息投递 | 原帖、发送者、目标成员及投递记录；接受投递不代表成员已处理完请求 |
| 讨论进度 | 当前阶段、轮次、轮到谁、哪些成员已发言或跳过 |
| 共享 Todo | 工作内容、负责人、依赖、状态、成果和受阻原因；必要时记录预计修改范围 |
| 留言板 | 公屏帖子、回复、提及、作者和可追溯的原文；Pin 是对已有帖子的固定，不重复维护另一份正文 |
| 结果文档 | 汇总成果、验证证据、异议、未完成部分及是否已经上交 |
| 个人 Session | 自己的历史、工具记录、个人 Todo、下级工作及必要的消息读取位置 |

个人 Todo 保持当前语义，不因加入 Table 变成多人可改的共享清单。共享 Todo 要支持逐项认领和更新，不能用整表覆盖解决并发修改。两人同时认领同一事项只能有一人成功。不同任务触及同一文件时，认领成功不代表文件写入已隔离。

对于研究任务，尤其应保存**已经尝试的方法、失败原因和重新尝试所需的新条件**，避免成员被唤醒或压缩后重复无效工作。这些信息可以先放在任务说明和固定帖中。

### 上下文压缩与恢复

这份文档本身就是因为前一次压缩丢失了 Table 的讨论而建立的。Table 的原始要求、共享状态、证据和重要决定不应只存在于某个成员的模型摘要里。

- 保持共同规则和工具定义稳定，不将整个动态留言板或 Todo 反复写入系统提示词前缀。
- 在轮到发言、收到新任务或压缩恢复时，提供当前阶段、原始任务、本人工作、重要变更和未处理请求；长资料按引用读取。
- 固定帖要保留来源。成员假设、调查事实、团队决定和上级要求不可互相替代。已被修正的结论应能追溯到后续说明。
- 成员在一次 Task 结束后仍有可能参加复核。活跃 Table 的成员不能因为当前没有运行任务就被清理。归档和保留期限待定。

## 4. 与 Clonoth 现有实现的关系

### 插件与核心的职责划分

- **Table 插件**负责成员寻址、聊天记录、共享 Todo、结果文档，以及根据投递和执行情况安排下一次通知。优先考虑内置插件，复用已有 `execution` 接口，不在 Engine 推理循环和 Supervisor 的任务路由中逐项判断讨论、认领或复核阶段。
- **Supervisor** 负责保留成员 Session、校验投递权限、选择承接 Task、创建执行和路由结果。检查与投递须在同一受保护的操作中完成，避免插件先查再发时目标恰好结束，或两条并发消息各自创建新 Task。重试要能识别同一条投递。
- **Engine** 按已有机制执行 Task、处理 preempt、保存上下文并返回结果。建议把共同协作规则放在插件的一份提示词资源中，阶段、发言顺序、发送者等作为当次输入提供。上文的提示示例不是要求为每个成员或状态编写独立模板。

[插件系统的 execution 接口](plugin-system.md) 通过 `ensure_member_session()` 创建可独立寻址的持久子会话，通过 `deliver_member()` 向已授权的成员投递消息。`_route_receipt()` 为成员选择已有入口 Task 或创建无分支的新 Task。工作回调也遵守该规则。成员输出由插件从运行时事件和快照获取，不逐条发给发布者。

相关源码：

| 源码 | 可参考的能力及限制 |
|---|---|
| [supervisor/state.py](../supervisor/state.py) | `get_or_create_child_session` 支持 `fresh`、`fork`、`accumulate`。需要核查成员独立寻址、复用键及空闲子会话过期规则。 |
| [supervisor/session.py](../supervisor/session.py) 与 [supervisor/execution_runtime.py](../supervisor/execution_runtime.py) | 临时入口分支可解析到持久会话。现有 `preempt_execution` 面向受校验的主执行链，不能直接当作平级成员邮箱。 |
| [engine/inference/pseudo_handlers.py](../engine/inference/pseudo_handlers.py) 与 [engine/context.py](../engine/context.py) | `spawn_worker`、`manage_workers` 是现有委派和下级管理入口。平级成员可通信不代表有权抢占、取消对方的任务。 |
| [supervisor/task_router.py](../supervisor/task_router.py) | `_route_session_id_for_task_locked` 服务于用户可见路由；`_inject_dispatch_result_via_origin_locked` 根据委派来源回送结果。嵌套时需核对两者是否指向不同会话。 |
| [engine/runner.py](../engine/runner.py) 与 [engine/builtin/agent_manage.py](../engine/builtin/agent_manage.py) | 子会话加载独立历史；默认 `_worker` 模板没有声明 `spawn_worker`。递归委派必须明确授权，不能默认放开全部节点权限。 |
| [plugins/ide/todo.py](../plugins/ide/todo.py) 与 [工具及 Goal 文档](tools_and_evolution.md) | 参考实际会话归属、并发更新校验与持久化。同步子任务可能需要从 `input.child_session_id` 识别所属成员，不能只看 `task.session_id`。 |
| [engine/compact_flow.py](../engine/compact_flow.py) | 压缩输入有长度限制。不能依赖反复压缩的成员历史保存唯一一份团队决定。 |

**实现时最容易混淆的是三种身份：当前执行者、直接委派者、用户界面所属会话。** 在上例中，B1 的上下文属于 B1，Table B 的成果交给 A2，用户在 S0 可以查看执行进展。展示在 S0 不等于把 B1 的消息注入 S0。上级停止、会话重置或旧执行迟到时，还要校验当前委派关系，不能让过期结果重新启动已结束的团队。

## 5. 首版建议与后续研究

**先验证一次完整的 Table 协作。** 上级不指定分工，三个成员用独立会话依次调查和发言，填写共享 Todo，随后并行工作。成员可以在公屏求助并定向联系同伴。结束时依次复核同一份结果文档，允许补做遗漏工作，最终仅向直接上级提交一次。

建议验证以下情况：

1. 同一 Node 创建多个成员，历史、个人 Todo 与消息寻址互不混淆；首位发言者没有额外权限。
2. 发言后计划发生变更，早先发言的成员执行前能获得最终分工；重复认领不会同时成功。
3. 普通公屏消息不触发全员推理。`@B` 在 B 工作时追加 preempt，空闲时在原 Session 新建 Task；两条消息同时到达或恰逢 Task 结束时，不丢失、不重复处理，也不创建互相独立的并行分支。
4. 某成员创建 Worker 和子 Table，子桌不能读取主桌留言板，结果不越过直接委派者。
5. 全员空闲但仍有必要的后台结果时不提前上交；全员互相等待时不会无限停滞。
6. 复核发现遗漏后能补做再复核；成员压缩或恢复后仍能查到原始要求和证据；不会重复发言或上交。

### 先不做的部分

- 不先实现任意 JavaScript、YAML 或其他通用编排语言，不要求上级预先写完整流程。
- 不先为不同领域建立多套阶段类型、固定领导角色或独立的 Agent 身份系统。
- 不要求同一个成员 Session 同时加入多个 Table。创建子桌并担任发布者已能表达递归委派。
- 私聊、多频道、独立工作日志、自动扩大团队规模、独立探索后统一公开等，可以在实际协作验证后再讨论。

后续如果确实需要自动编排，可先看共享 Todo 的依赖关系和成员等待条件是否已经够用。批量、可重复的执行更适合独立 Workflow；成员可调用 Workflow，不必把每个临时执行者加入 Table。曾讨论的三种执行方式是顺序、并行、独立提交后统一公开，并未决定引入新的阶段配置协议。

### 后续验证

- 在线模型实际使用时，检查讨论长度、重复认领、定向消息和共享文档冲突。
- 评估按依赖只通知相关成员和归档清理。首版不自动清除已完成团队的持久成员会话。
- Web 端使用 `adapters/web/frontend/test/timeline.cjs` 中的 Table 浏览器用例验证分组、成员导航、面板操作及卸载回退。后端可运行：

```sh
python -m pytest -q tests/test_member_runtime.py tests/test_agent_table.py tests/test_table_*.py tests/test_web_member_session.py
```

## 6. 研究资料与适用范围

以下资料解释了设计动机，不是 Clonoth 必须照搬的规则。

- [OpenAI：Navier–Stokes 研究公告](https://openai.com/index/navier-stokes-solution/)：按问题变体分组，组内通信，阶段性整理并交换成果，由研究人员调整资源。没有公开完整的组内调度协议。未找到足以确认[扩展黎曼猜想研究](https://github.com/openai/math/blob/main/history.md)采用相同编排的第一手资料。
- [OpenAI：Cycle Double Cover 研究提示词](https://cdn.openai.com/pdf/04d1d1e4-bc75-476a-97cf-49055cd98d31/cdc_prompt.pdf)：保留独立方向，记录受阻原因，交叉验证后再集中研究。提示词中的根 Agent 不等于本设计中的桌内领导。
- [OpenAI 研究人员访谈，约 47:17](https://forum.openai.com/public/videos/event-reeplay-using-ai-at-scale-to-solve-math-and-science-challenges-discussion-with-an-openai-researcher-2026-10-14)：多个研究会话可以自行联系和交流。这是使用经验，不是数学研究系统的完整规格。
- [OpenAI：跨样本通信](https://openai.com/safety-alignment/misalignment-reports/unauthorized-artifactory-writes-and-cross-sample-communication/)、[公共 Wiki 事件说明](https://openai.com/hugging-face-incident-and-misalignment)、[EIM1 目标偏移初报](https://openai.com/safety-alignment/misalignment-reports/unexpected-goal-drift-during-use-of-an-internal-model-outside-its-approved-safety-case/)：持久交流能影响后续成员判断，需保留消息来源、授权和任务边界。不能据此断定留言板本身导致目标偏移。
- [Codex 多 Agent 工具定义](https://github.com/openai/codex/blob/f3db17136230eb1613c06906ee78aa6c13619c9f/codex-rs/core/src/tools/handlers/multi_agents_spec.rs)：区分普通消息与可以唤醒空闲成员的后续任务。
- [DeepSeek Harness Team](https://github.com/deepseek-ai/deepseek-harness/blob/9e7a0955611d0ce6ad198b8b750cbb90ee1d120b/packages/team/agent-team/README.zh.md)：复用子代理运行时，任务认领有并发校验，改变任务板不等于启动推理。Clonoth 需要独立的桌间隔离，不能简单把整棵执行树视为一个团队。
- [Claude Code Agent Teams](https://code.claude.com/docs/en/agent-teams) 与 [Dynamic Workflows](https://code.claude.com/docs/en/workflows)：团队交流和程序化批量执行是两种不同能力。前者有固定负责人且不支持嵌套团队，与本设计不同。
- [Hugging Face 千 Agent 实验](https://huggingfaceswarms-scaling-swarms.hf.space/) 与 [Msgboard](https://github.com/huggingface/msgboard)：避免同时启动导致重复工作，按讨论串与提及选择性通知；固定消息和通知可以独立。该实验中压缩消耗约占输出 Token 的 23%，留言约占 6%，不直接作为 Clonoth 的成本预测。
