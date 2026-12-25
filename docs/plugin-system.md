# Clonoth 插件系统

本文说明 Clonoth 当前的两类扩展机制：P1 Provider Registry 和 P3 Hook System。前者用于扩展模型服务提供方，后者用于在推理循环的固定位置插入处理逻辑。

## P1 Provider Registry

Provider Registry 位于 `providers/__init__.py`。它的职责是把配置中的 provider 名称解析为具体的 `BaseProvider` 子类，避免推理循环继续维护固定的 `if-elif` 分支。

### 自动发现

包加载时会调用 `auto_discover()`。它会扫描 `providers/` 目录下的普通 Python 模块，并跳过包、`__init__.py` 和 `base.py`。每个模块被导入后，注册表会检查其中定义的类：

1. 类必须是 `BaseProvider` 的子类。
2. 类不能是 `BaseProvider` 本身，也不能含有未实现的抽象方法。
3. 类必须定义在当前被扫描的模块中。
4. 类属性 `provider_name` 必须是非空字符串。

满足条件的类会按小写后的 `provider_name` 注册到 `ProviderRegistry`。同名注册会用新的类覆盖旧的类，这使重复导入、热重载和测试环境中的重复注册保持幂等。

Provider 的卸载记录以注册表实例和渠道名称作为键。同一个键重新注册时，旧卸载记录被移除但不会立即执行；旧插件卸载不会删除新插件的登记。共享 `DisposalLedger` 的 `record()`、`add()` 支持可选 `key`，不传时仍逐条累计；`forget()` 用于移除已手动释放的记录，`counts()` 只返回各插件的登记数量。

当前内置 provider 名称包括：

| provider_name | 类 |
| --- | --- |
| `openai` | `OpenAIProvider` |
| `deepseek` | `DeepSeekProvider` |
| `anthropic` | `AnthropicProvider` |
| `gemini-aistudio` | `GeminiAIStudioProvider` |
| `gemini-vertex` | `GeminiVertexProvider` |
| `openai-responses` | `OpenAIResponsesProvider` |

`providers/gemini.py` 保存 Gemini 共同实现，`provider_name` 为空，因此不会注册为渠道。两个具体类型分别定义在 `gemini_aistudio.py` 和 `gemini_vertex.py`。旧名称 `gemini` 不再接受，不提供兼容别名。

### BaseProvider ABC

`BaseProvider` 定义在 `providers/base.py`。所有 provider 都必须继承它，并实现统一的调用接口。

关键接口如下：

| 成员 | 说明 |
| --- | --- |
| `provider_name: str` | 自动发现和节点配置使用的稳定 key。 |
| `__init__(model: str, name: str = "")` | 保存模型名和 provider 实例名。未传 `name` 时回落到 `provider_name`。 |
| `prepare_history(messages, tool_mode)` | Provider 内部选择历史表示；接收完整内部消息，在独立副本上转换。 |
| `build_payload(messages, tools, tool_mode, stream)` | Provider 构造 API 请求体；诊断也使用该公开接口，不猜测私有方法签名。 |
| `chat(messages, tools, tool_mode)` | 非流式模型调用，接收内部历史，返回 `ProviderResponse`。 |
| `chat_stream(messages, tools, tool_mode, on_text, on_thinking)` | 流式模型调用，输入契约与非流式一致。 |

`ProviderResponse` 是 provider 返回给引擎的统一结果结构。正常的供应商错误，例如超时、HTTP 4xx/5xx 或非法响应，应尽量返回 `ProviderResponse(ok=False, error="...")`，而不是依赖异常作为常规控制流。

### 思考展示与协议回传

`ProviderResponse.reasoning` 是统一的思考展示文本，可以来自接口返回的推理文本或摘要。不再增加独立的 `thought_summary` 响应字段；历史消息只保存 `reasoning`，不另存可以由文本推导的 `has_reasoning`。流式 `stream_end` 事件中的同名标记表示本次是否输出过思考片段，继续保留。

Engine 保存展示文本与 Provider 元数据，不再将展示内容复制为 `reasoning_content`。OpenAI 兼容接口与 DeepSeek 将实际返回的原生思考字段保存在各自的 `provider_meta` 中。OpenAI 默认只读取和展示思考，不发送非标准思考字段；配置 `reasoning_field` 后，才从同渠道的原始数据恢复对应请求字段。DeepSeek 默认使用 `reasoning_content`，仅对带有旧 DeepSeek 元数据标识的同渠道历史保留兼容读取；新记录以私有原始字段为准。关闭思考或使用文本工具历史时不发送该字段，不将其他渠道的展示文本用作回传数据。

Gemini、Anthropic、Responses 的原始响应块、签名与加密数据继续由对应 Provider 保存和处理。即使其中包含与展示文本相同的内容，也不能因此删除或改写原始块。签名或加密校验失败时，可在本次请求的独立副本中删除被拒绝的协议数据并有界重试；这不会修改已保存的元数据。

旧历史中的 `thought_summary`、`thinking_text` 和 `thinking` 继续用于恢复展示。旧正文与摘要同时存在且不同的，合并到统一展示文本中；读取过程不修改历史文件。前端继续使用现有的思考展示结构。

### 历史输入与转换职责

Engine 向所有 Provider 传入本轮有效的内部历史及 `tool_mode`，不按渠道名称或能力开关选择历史表示。内部历史包含结构化 `tool_calls` 和 `_meta`；Provider 负责把这些信息转换为其 API 接受的字段，不能将内部字典直接发送到远端。

Engine 只准备请求副本、过滤临时消息和展示信息、解析已允许的本地附件，并运行 `before_llm_call`。主请求、备用请求、压缩后重建请求共用这一准备流程。普通重试复用钩子处理后的输入，并为每次 Provider 调用提供独立副本。

公共工具协议实现位于 `providers/tool_format.py`。Engine 仍可通过原有模块路径使用工具定义和响应解析功能，但 Provider 不依赖 `engine.inference`。各 Provider 自行决定采用普通格式转换、保留自身元数据，或直接处理内部工具记录。`tool_mode` 默认 `native`；节点运行时明确传入配置的模式。

旧历史中的文本工具结果，只在能够匹配已有调用时，才在请求副本中恢复为结构化结果；之后再按 Provider 选择的模式转换。持久化和压缩所用清理函数的默认行为不变，不重写原始历史。

Gemini 重放原始响应前，会核对其中的函数调用与清理后的工具记录。完整记录保留原始 `parts` 和签名；不一致的调用及其已有结果仅作为文本保留，不补造结果，也不将签名移到其他调用上。这是因为并行调用可能只有第一个 `functionCall` 携带签名，不能删除其中一个片段后假定剩余签名仍适用。规则见 [Google 的签名处理说明](https://docs.cloud.google.com/vertex-ai/generative-ai/docs/thought-signatures)。

Responses 同样核对原始 `raw_output` 中的 `function_call.call_id`、名称与参数是否对应当前工具记录。损坏缓存不再重新引入已移除的调用，也不补造工具输出。流式正文与摘要按增量到达顺序展示；仅收到最终完成对象时，从该对象补充展示内容和工具调用。

图片限制同样属于 Provider：通用附件解析不再统一删除 assistant 图片；OpenAI Chat Completions 与 Anthropic 分别处理其 assistant 图片限制，DeepSeek 在自己的请求构造中处理不支持的图片输入。

备用响应使用实际响应渠道记录历史元数据，不改变下一轮的默认 Provider。错误快照通过公开构造器重建请求体，标记 `converted_payload_reconstructed: true`；这不是网络抓包，也不表示记录了每一次备用请求。

自定义 Provider 的 `chat`、`chat_stream` 必须接受 `tool_mode`，并在其内部完成历史转换。可以复用基类的 `prepare_history`，也可以自行处理内部历史；不会获得引擎按名称提供的特殊处理。

### provider_name 与运行时解析

节点配置中的 `provider` 字段就是 `ProviderRegistry` 的 key。明确填写的名称必须已经注册，否则节点加载时报错。字段为空时仍继承全局默认渠道。

运行器创建 provider 时会调用 `provider_registry.get(name)`。未注册的全局或会话级渠道名称同样报错，不会静默回退到 `openai`。实例化时会准备以下参数，并根据构造函数签名过滤不支持的参数：

- `http`
- `api_key`
- `base_url`
- `model`
- `provider_options`

非 OpenAI provider 的环境变量前缀由 provider 名称转换而来。例如 `my-provider` 会读取 `MY_PROVIDER_API_KEY` 和 `MY_PROVIDER_BASE_URL`。

## P3 Hook System

Hook System 位于 `engine/hooks/`。它提供一个进程内的 `hook_registry` 单例，也允许测试或局部逻辑创建新的 `HookRegistry` 实例。

加载器默认分别保留每个 handler 实例的 `teardown()`。只有管理同一共享资源的实例才应声明稳定、可哈希的 `teardown_key`，使新登记替换旧回调；例如 MCP 桥。每个实例持有独立资源的插件不应设置该属性，以免丢失旧实例的清理记录。

Hook 的目标是把推理循环中的横切逻辑移出 `engine/inference/ai_step.py`，例如上下文压缩、取消检查、审批、附件收集和纯文本响应策略。

### HookRegistry 行为

`HookRegistry` 按 hook point 保存 handler 列表。注册时使用 `handler.name` 去重，同一 hook point 下同名 handler 会被新实例替换。handler 按 `priority` 从高到低执行。

`fire(hook_point, ctx)` 会依次调用 handler 的 `handle(ctx)` 方法。handler 抛出的异常会被记录日志，不会中断整个推理循环。返回规则如下：

- 返回 `None` 表示不介入。
- 返回 `HookResult(modified=True)` 表示修改了 `HookContext`，但允许后续 handler 继续执行。
- 返回 `HookResult(block=True)`、`HookResult(skip_step=True)` 或带有 `action` 的结果会停止当前 hook 链。
- 多个非终止 handler 的 `modified` 标记会被聚合。

### Handler 协议

所有 handler 都继承 `engine.hooks.Handler`。最小协议如下：

| 成员 | 说明 |
| --- | --- |
| `name` | handler 的唯一名称。用于去重和替换。 |
| `priority` | 执行优先级。数值越大越先执行。 |
| `async handle(ctx)` | 处理一次 hook 事件，返回 `HookResult` 或 `None`。 |

### HookContext

`HookContext` 是传给 handler 的上下文对象。字段如下：

| 字段 | 说明 |
| --- | --- |
| `messages` | 当前消息列表。部分 handler 会原地修改它。 |
| `tools` | 当前可见工具定义。 |
| `node` | 当前节点定义。 |
| `provider` | 当前 provider 实例。 |
| `rctx` | 当前 `RunContext`。 |
| `step` | 当前推理步数。 |
| `response` | 当前 provider 响应。只在相关 hook 点提供。 |
| `tool_call` | 当前单个工具调用。只在单工具 hook 点提供。 |
| `tool_calls` | 当前一批工具调用。 |
| `extra` | 每个 hook 点的附加数据。用于传递 loop state、工具结果、注入材料等。 |

常见 `extra` 字段如下：

| hook point | 常见 extra 字段 |
| --- | --- |
| `before_prompt_build` | `runtime_cfg`、`instruction_text`、`history`、`attachments`、`system_prompt` |
| `before_step` | `loop_state`、`step_count` |
| `before_tool_call` | 整轮检查时有 `pseudo_calls`、`real_tool_calls`；单个真实工具检查时有 `real_tool_calls` |
| `after_tool_call` | `loop_state`、`tool_result`、`tool_attachments` |
| `after_llm_call` | `loop_state` |
| `before_response` | `loop_state` |
| `on_task_end` | `loop_state`、`step_count`、`task_action` |
| `on_task_error` | `loop_state`、`step_count` |

### HookResult

`HookResult` 表示 handler 对推理循环的决策。

| 字段 | 说明 |
| --- | --- |
| `block` | 阻止当前动作。调用方通常会把 `error_message` 或 `reason` 写回模型。 |
| `skip_step` | 跳过当前 step 或当前处理单元。具体语义由触发点决定。 |
| `action` | 终止性 `TaskAction`。用于 finish、fail、dispatch、cancel、preempt 等控制流。 |
| `reason` | 面向内部或模型的简短原因。 |
| `error_message` | 更明确的错误文本。 |
| `modified` | 表示 handler 修改了上下文或运行状态。 |
| `channels` | 点特设的通道值。fire 点从 `result.channels.get(name)` 读取。 |

通道（channels）：点特设的返回值放在 `channels` dict 里，不再占用 HookResult 的公共字段。
handler 返回 `hook_result(channels={"execution": ...})`；registry 按 CHANNEL_SEMANTICS 聚合
（execution 单主 first、result_override 按键 merge、intercepted 或聚合，未知键默认 first），
fire 点从 `result.channels.get(name)` 读取。新增通道只需在 registry 的 CHANNEL_SEMANTICS
表加一行，不改 HookResult 类型。断链时聚合值写入终止结果的 channels。

### 钩子点列表

契约表以 `engine/hooks/registry.py` 的 `HOOK_POINTS` 为准（含 extra 字段与通道语义）；注册未声明的点会打警告。当前 13 个 hook point：

engine 推理进程（async afire）：

| hook point | 触发时机 | 典型用途 |
| --- | --- | --- |
| `before_prompt_build` | 初始 messages 组装完成后、发送 LLM 前。 | 过程性拦截；向 prompt 贡献内容应优先用 prompt sections。 |
| `before_step` | 每轮推理开始前。 | 取消检查、preempt 注入、上下文压缩。 |
| `after_llm_call` | provider 返回 `ProviderResponse` 后。 | 统计 token 用量。 |
| `before_tool_call` | 工具执行前。 | finish 并列保护、审批、工具策略。 |
| `terminal_tool` | 终止型伪工具（finish/ask）实际执行前。 | preempt 拦截：channels 的 `intercepted` 表示已写拦截结果、跳过执行但任务继续。 |
| `execute_tool` | 真实工具执行策略点（start 事件后、执行前）。 | 执行策略接管：channels 的 `execution`（awaitable 或 async_started 标记），单主。授权仍归 before_tool_call。 |
| `after_tool_call` | 同步真实工具执行后、事件与 entry 写回前。 | 收集附件；channels 的 `result_override`（raw_inline/truncated/ref）改写结果呈现，按键合并。 |
| `before_response` | 纯文本回复发出前。 | hybrid 隐式 finish、tool-only 重试。 |
| `on_task_end` | 任务正常结束时。 | 保存上下文快照、收尾统计。 |
| `on_task_error` | 任务异常时。 | 保存错误现场。 |

supervisor 进程（sync fire）：`on_inbound_message`、`on_schedule_tick`、`on_entry_task_complete`。

## 内置 handler

内置 handler 统一放在 `engine/builtin/`。AI 节点和 supervisor 启动时通过 `auto_discover_and_register(hook_registry)` 扫描 `PLUGIN_META` 并注册。注册是幂等的，因为 `HookRegistry` 会按 handler 名称替换旧实例。

[AutoC 2026-08-27] 条目可以是单文件（`xxx.py`）或目录包（`xxx/__init__.py`）：一个含 `__init__.py` 的子目录是一个插件，内部模块（如 `mcp/mcp_runtime.py`）保持私有，与外部插件的目录包规则一致。下划线开头或无 `__init__.py` 的目录不参与发现。

| handler 类 | name | hook point | priority | 说明 |
| --- | --- | --- | ---: | --- |
| `PreemptChecker` | `preempt_checker` | `before_step`、`terminal_tool` | 100 | 检查取消请求和软打断状态。需要注入新用户消息时，调用 `rebuild_dynamic_context` 重建动态上下文（经 prompt sections）并追加新消息。 |
| `CompactChecker` | `compact_checker` | `before_step` | 50 | 在循环顶部执行 microcompact、闲置后的 proactive snip，并在上下文超过阈值时触发系统压缩节点。 |
| `KnowledgeInjector` | `knowledge_inject` | 无（目录插件） | 50 | 在 `__init__` 中通过 `ctx.contributions.prompt_sections` 注册 `knowledge_static` / `knowledge_dynamic` 两个 section，统一构建 skill、memory 的静态与动态注入内容；同时提供六个 skill/memory CRUD 工具（engine）；supervisor 进程挂 `admin/config` 下五个 skills 端点与设置面板静态资源（`web` 声明 settings 槽位 tab，icon 可声明），端点复用插件内的 catalog 解析器。 |
| `FinishGuardHandler` | `finish_guard` | `before_tool_call` | 100 | 拒绝 `finish()` 与其他非 `intermediate_reply()` 工具在同一轮同时调用，避免任务终止后遗漏其他工具结果。 |
| `ApprovalHandler` | `approval` | `before_tool_call` | 90 | 在真实工具执行前调用 `RunContext` 上可用的审批接口，并把审批结果归一化为 `HookResult`。 |
| `AttachmentCollector` | `attachment_collector` | `after_tool_call` | 0 | 从真实工具结果中收集附件，写入局部附件列表和 loop state，供最终输出选择。 |
| `UsageTracker` | `usage_tracker` | `after_llm_call` | 0 | 读取 `ProviderResponse.usage`，累加到 `RunContext.total_usage`。 |
| `PlaintextRetryHandler` | `plaintext_retry` | `before_response` | 0 | 处理没有工具调用的纯文本响应。hybrid 模式下生成隐式 finish；tool-only 模式下追加重试提示，超过次数后失败。 |
| `ContextSnapshotSaver` | `context_snapshot_saver` | `on_task_end`、`on_task_error` | 0 | 保存循环上下文快照，并把 `context_ref` 和 `snapshot_saved` 写入 `ctx.extra`。 |
| `SpillPolicy` | `spill_policy` | `after_tool_call` | 0 | 工具结果截断与 artifact 溢出策略，经 `result_override` 通道改写结果呈现。 |
| `AsyncScheduler` | `async_scheduler` | `execute_tool` | 100 | 异步工具分派与 execute_command 自适应升级，经 `execution` 通道接管执行。 |
| `SessionActionsPlugin` | `session_actions` | 无（路由与 Web 插槽） | 100 | 保留 `POST /v1/sessions/{id}/retry`，新增 `POST /v1/sessions/{id}/history/{fork\|truncate}` 和 `POST /v1/sessions/{id}/new-in-workspace`。 |
| `McpPlugin` | `mcp` | 无（目录插件） | 50 | MCP 工具桥：engine 进程声明三个配置 CRUD 元工具并后台发现注册 `mcp_*` 工具（写入 reload 快照，mtime 监视配置变更）；supervisor 进程挂 `admin/config` 下三个 mcp-clients 端点与设置面板静态资源（`web` 声明 settings 槽位 tab，icon 可声明）。 |
| `AgentManage` | `agent_manage` | 无 | 100 | 提供 create_agent 工具。 |

无 hook 点的插件（knowledge_inject、session_actions、agent_manage）通过 `wants_context: true` 声明接收 EngineContext，在构造时注册 face 内容。

## 外部插件协议

外部插件放在工作区的 `plugins/` 目录。engine 与 supervisor 两个进程启动时各自扫描并加载启用的条目；插件管理器（设置区「插件」页）支持运行时装卸与启停。

条目形态与启用规则：

- 单文件 `my_plugin.py`，或目录包 `my_plugin/`（含 `__init__.py`）。
- 不以 `_` 开头、不以 `.disabled` 结尾（停用 = 重命名加后缀，启用 = 去掉后缀）。

插件模块必须提供 `PLUGIN_META`（推荐，自动发现模式）或 `register(ctx)` 函数。

`PLUGIN_META` 的字段如下：

| 字段 | 说明 |
| --- | --- |
| `name` | 插件名称。建议与条目名一致；不一致时 loader 打警告。 |
| `version` | 插件版本。 |
| `description` | 插件说明。 |
| `author` | 作者。 |
| `handler_class` | 可选。hook handler 类名；配合 `hook_points` 构成自动发现模式。 |
| `hook_points` | 可选。`[(hook点, 方法名)]` 列表，loader 自动注册。 |
| `priority` | 可选。hook 执行优先级，缺省读实例的 `priority` 属性。 |
| `wants_context` | 可选。为 true 时 handler 类构造收到 EngineContext；不声明则零参构造。 |
| `tools` | 可选。工具声明列表，注册进 ToolRegistry。 |
| `web` | 可选。前端贡献（panels/slots/annotators/styles），见后文。 |
| `requires` | 可选。依赖的插件名列表，按依赖序加载，缺失则跳过并记录。 |
| `processes` | 可选。`["engine"]` / `["supervisor"]`，限定加载进程；不匹配的进程跳过（不算失败）。 |
| `hooks` | 展示用。插件注册的 hook point 列表（供管理界面展示）。 |

register 形态（无 handler 类时）：

```python
def register(ctx) -> None:
    ctx.hooks.register("before_step", my_handler)   # 拦截型
```

`ctx` 始终是 `EngineContext`（见后文「EngineContext 注册面」）。旧式 `register(hook_registry)` 签名已废弃，加载会失败并给出迁移指引。

加载语义：

- 加载失败不阻断其他插件；失败原因记录在 loader 错误表，插件管理界面红字展示。
- 重复加载时 handler 按名称替换；卸载是彻底的——注册返回的 disposer 按插件归档，卸载时逆序回放。
- `client.slots[].script` 与 `client.styles` 支持内联字符串或 `{"file": "client/x.js"}` 文件引用（加载时内联，含目录穿越校验）。

最小插件示例（PLUGIN_META 模式）：

```python
PLUGIN_META = {
    "name": "my-hook",
    "version": "1.0.0",
    "description": "示例外部插件。",
    "author": "local",
    "handler_class": "MyHandler",
    "hook_points": [("before_step", "handle")],
}


class MyHandler:
    name = "my-hook"
    priority = 10

    async def handle(self, ctx):
        return None
```

register 模式示例：

```python
PLUGIN_META = {"name": "my-hook", "version": "1.0.0"}


def register(ctx) -> None:
    ctx.hooks.register("before_step", MyHandler(), priority=10)
```

## 开发指南：新增 Provider

新增 provider 时，优先把文件放入 `providers/`，并让类继承 `BaseProvider`。当前外部插件加载器只加载 hook 插件，不会从 `plugins/` 中发现 provider。

建议步骤如下：

1. 新建 `providers/my_provider.py`。
2. 定义继承 `BaseProvider` 的类。
3. 设置非空、全小写、稳定的 `provider_name`。
4. 实现 `chat()` 和 `chat_stream()`。
5. 在节点 YAML 中设置 `provider: my-provider`。
6. 为新 provider 编写最小单元测试，验证 `provider_registry.list()` 能看到名称，并验证正常响应和错误响应都会返回 `ProviderResponse`。

示例骨架：

```python
from __future__ import annotations

from typing import Any, Awaitable, Callable

import httpx

from .base import BaseProvider, ProviderResponse


class MyProvider(BaseProvider):
    # 目的：让 ProviderRegistry 自动发现并注册这个 provider。
    # 做法：声明稳定的 provider_name，节点配置会使用同一个字符串。
    # 原因：推理循环不再维护具体 provider 的 if-elif 分支。
    provider_name = "my-provider"

    def __init__(
        self,
        *,
        http: httpx.AsyncClient,
        api_key: str,
        base_url: str | None,
        model: str,
        provider_options: dict[str, Any] | None = None,
    ) -> None:
        # 目的：保持实例 name 与 registry key 一致。
        # 做法：把 provider_name 传给 BaseProvider。
        # 原因：下游可能读取 provider.name 判断 provider 特性。
        super().__init__(model=model, name=self.provider_name)
        self._http = http
        self._api_key = api_key
        self._base_url = (base_url or "https://example.com").rstrip("/")
        self._options = provider_options or {}

    async def chat(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_mode: str = "native",
    ) -> ProviderResponse:
        # messages 是内部历史，需由本 Provider 按 tool_mode 转换并构造请求。
        # 目的：把供应商响应转换为统一的 ProviderResponse。
        # 做法：在这里完成请求、错误归一化和工具调用解析。
        # 原因：引擎只依赖 BaseProvider 合约，不理解供应商私有格式。
        return ProviderResponse(ok=False, error="not implemented")

    async def chat_stream(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_mode: str = "native",
        on_text: Callable[[str], Awaitable[None]] | None = None,
        on_thinking: Callable[[str], Awaitable[None]] | None = None,
        on_tool_delta: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> ProviderResponse:
        # 目的：提供与非流式接口一致的最终结果。
        # 做法：流式片段通过回调送出，结束时仍返回 ProviderResponse。
        # 原因：推理循环需要统一读取文本、工具调用、reasoning、usage 和附件。
        return await self.chat(messages=messages, tools=tools, tool_mode=tool_mode)
```

## 开发指南：新增 Hook Handler

新增 hook handler 时，先确定要插入的 hook point，再判断是否需要外部插件形式。如果逻辑属于内置核心行为，可放在 `engine/builtin/`，并在文件内声明 `PLUGIN_META`；如果逻辑属于本地定制，应放入 `plugins/`。

建议步骤如下：

1. 选择一个 hook point。
2. 定义继承 `Handler` 的类。
3. 设置稳定且唯一的 `name`。
4. 设置合适的 `priority`。
5. 在 `handle(ctx)` 中只读取当前 hook point 明确提供的数据。
6. 修改 `ctx.messages` 或 `ctx.extra` 后返回 `HookResult(modified=True)`。
7. 需要阻止工具或步骤时返回 `HookResult(block=True, reason="...")` 或 `HookResult(skip_step=True)`。
8. 需要结束或转交任务时返回带 `action` 的 `HookResult`。
9. 为 handler 编写测试，覆盖不介入、修改、阻止和异常容错等路径。

示例 handler：

```python
from engine.hooks import Handler, HookContext, HookResult


class RequireSafeToolName(Handler):
    # 目的：让注册表能幂等替换这个 handler。
    # 做法：声明唯一 name，并使用较高 priority 在工具执行前优先运行。
    # 原因：安全策略应早于真实工具执行生效。
    name = "require_safe_tool_name"
    priority = 80

    async def handle(self, ctx: HookContext) -> HookResult | None:
        # 目的：只处理单个真实工具调用场景。
        # 做法：没有 ctx.tool_call 时直接返回 None。
        # 原因：before_tool_call 也会用于整轮工具调用检查。
        if ctx.tool_call is None:
            return None

        tool_name = getattr(ctx.tool_call, "name", "")
        if tool_name.startswith("danger_"):
            # 目的：阻止不允许的工具执行。
            # 做法：返回 block=True，并提供可写回模型的错误信息。
            # 原因：调用方会保持工具调用配对完整，再让模型修正下一步行为。
            return HookResult(
                block=True,
                reason="unsafe_tool_name",
                error_message=f"Tool {tool_name} is not allowed.",
            )

        return None
```

注册到外部插件时，在 `plugins/my_policy.py` 中提供 `register()`：

```python
def register(ctx) -> None:
    # 目的：把本地策略接入工具调用前检查。
    # 做法：注册到 before_tool_call（经 EngineContext 的 hooks 注册面）。
    # 原因：真实工具执行前是阻止危险工具的合适位置。
    ctx.hooks.register("before_tool_call", RequireSafeToolName())
```

或直接使用 PLUGIN_META 自动发现（`handler_class` + `hook_points`），无需 `register()` 函数。

## EngineContext 注册面（2026-08 统一入口）

插件加载时收到的 `ctx` 是 `EngineContext`，三类注册面各一个字段：

- `ctx.hooks`（拦截型）：HookRegistry，13 个 hook 点。通道语义集中在 `channels` dict（CHANNEL_SEMANTICS 表：execution 单主、result_override 按键合并、intercepted 或聚合、未知键默认 first），支持 stop_chain 断链。
- `ctx.providers`（渠道型）：ProviderRegistry，模型后端注册。
- `ctx.contributions`（声明型容器）：按名挂载 face，用 `get(name)` 取用。当前已挂载：`prompt_sections`（engine）、`routes`（supervisor）、`nodes`（engine + supervisor）。新增 face 不需要改框架，调用 `Contributions.mount(name, face)`。

### Web 输入工具栏与提交扩展

输入框附近的注册位置通过现有 `web.slots` 声明，不新增按钮注册系统：

- `input_controls`：紧贴输入框外侧上边框的普通布局工具栏，适合 Goal 输入切换或未来的思考强度控件。没有贡献时不占位置。
- `input_status`：保留原有输入框上方浮动状态插槽的位置和布局，不因 Goal 调整而改变其他插件行为；Goal 不再使用此插槽。
- `input_above`：原有右侧浮动区，继续供技能挂载、文件补全等插件使用，不混作新工具栏。
- `input_toolbar_left/right`：输入框内部底部工具栏，保持原有语义。

输入区插件上下文可带 `ctx.composer`。这是当前输入框实例的能力，不通过 DOM 查询、拦截 Enter 或改写 React 受控控件实现。`registerMode({id, label, placeholder, command?, onSubmit})` 注册一种提交用途，返回 disposer；`setMode(id, text?, metadata?)` 切换用途或显式载入编辑正文，metadata 可保存编辑基准。`getState(id)` 返回当前会话草稿范围内的模式私有状态，用于保留未确认的请求身份；普通插件卸载不清除它，登出统一清理。`mode`、`busy` 提供当前输入状态。插件卸载时撤销注册，保留未提交草稿，不自动把目标发送为普通消息。

宿主负责输入框、键盘与输入法行为、附件上传、会话准备和提交互斥；模式的 `onSubmit` 收到正文、已上传附件路径、固定 session/conversation 身份、requestId、AbortSignal 和模式私有 state。插件负责业务 API，不得重用普通聊天发送再触发一次业务提交。Goal 插件将附件路径加入文字：空目标或已完成目标使用 `action="create"` 新建并启动，未完成目标使用 `action="submit"` 修改并保留累计预算。已完成时新建需确认替换专属记录；操作类型与 revision 一同固定，冲突后不得自动换成新建。旧插件未声明 `capabilities.create` 时不回退到 submit。`/goal` 是前端提交前缀，不是后端命令解析协议。

插件面板可声明 `standalone: false`，仅注册右侧面板而不自动增加 Header 按钮，适合由 `header_actions` 的动态状态入口调用 `openPanel` 打开。`header_actions` 接收当前 `sessionId` 与 `isChildSession`。此前为移动端增加的 `right_panel_actions`、Goal／系统导航以及相关标题栏覆盖已撤回。两端的输入区 Goal 按钮均打开原有右侧面板；桌面主输入框编写，只要 Goal 侧栏仍打开，提交成功后也保持 Goal 输入模式；关闭侧栏后才恢复普通输入。切换回旧会话时，若侧栏已关闭，只恢复正文而不恢复旧 Goal 模式；用户显式输入 `/goal` 仍按命令提交。移动端由 IDE 面板提供文本框和开始按钮；running/waiting/reviewing 时默认隐藏编辑区，显式点击“修改目标”后才显示，提交按钮标明“修改并重新开始”。关闭重开恢复状态展示，未提交草稿仍保留。顶部状态只在桌面显示。

面板的脚本执行前即可读取 `window.__CLONOTH_PANEL__`。其中 `sessionId`、`viewportWidth` 和 `params` 提供会话、窗口宽度和入口查询参数。`request(path, init)` 通过宿主访问当前插件的 `/plugins/{owner}/...`，路径省略 `/v1`，认证由宿主处理。`close()` 关闭当前面板。宿主在面板卸载、会话或凭证变化时撤销通信通道并取消在途请求。IDE 使用 `call('setComposerMode', id, text, {sessionId, ...metadata})` 时，当前输入框仍会检查会话、子会话、提交状态和草稿替换确认。`metadata.focus: false` 可保留当前焦点。

输入区 `data.panelId/rightPanelOpen` 只报告宿主右栏状态。IDE 插件据此在关闭按钮、遮罩或滑动收起后退出自己的输入模式并保留正文，不调用 Goal 暂停接口。需要收起 Goal 所在侧栏时，插件显式调用通用 `setRightPanelOpen(boolean)`，其他面板关闭行为不变。

`composer.getDraft()/setDraft(text)` 以及对应宿主 action `getComposerDraft({sessionId})`、`setComposerDraft(text, {sessionId})` 读写同一份草稿，不通过 DOM 操作 React。`submitComposer({sessionId})` 只提交已选择的注册模式，和表单共用一次 `submitDraft` 流程，包括附件上传、会话创建、互斥及错误保留。欢迎页允许空身份或 `no-session`，但一旦准备出真实会话，旧空身份立即失效。IDE 输入插件通过已有 `openPanel` intent 传递准备出的身份；欢迎页面板校验消息来源并经 `getComposerDraft` 确认后跟随，不放宽空身份校验，首次提交失败后仍可编辑和重试。`viewportWidth` 是宿主只读宽度，不是 iframe 宽度。

### execution face（supervisor 进程）

`ctx.contributions.get("execution")` 提供通用执行事实与受限操作；Core 不解释 Goal 或其他插件业务状态。实现位于 `supervisor/execution_runtime.py`。

- `session_info()` / `task_info()`：解析真实 session，校验执行身份；仅入口 branch 归父会话，普通子会话不合并。
- `transaction()`：短操作与状态校验使用宿主锁。禁止在此锁中发模型请求；评审等工作通过 `create_system_task()` 使用既有 Engine 调度。
- `subscribe()`：接收 ready、用户输入、工作区变化、会话移除、任务及最终候选通知；返回 disposer。
- `register_input_handler(callback, matches=...)`：仅处理实时用户输入。`matches(text)` 是无副作用的匹配函数，不匹配的普通聊天不写命令状态文件。返回直接应答时不再进入模型，Core 为命令保存独立输入和回复，不借用正在执行任务的触发身份。
- `submit_input()`：以稳定请求身份创建正常下一轮；`create_system_task()`：创建独立历史的插件系统任务，不自动恢复主 caller。
- `watch()` / `snapshot()`：限定执行来源，观察后代任务、后台工作及投递记录。快照版本不随心跳、暂停或无关任务变化；计算结束不代表结果已经由模型处理。`outputs` 是按持久 `sequence` 排列的 reply/finish 原文，具有稳定 `id`、`task_id`、`node_id`、`kind`、`text` 和 `attachments`；独立于原始证据预算。`truncated_task_ids` 标记原始证据不完整，`output_truncated_task_ids` 标记输出超限、身份冲突或旧存储缺失。输出内容及精确缺失身份参与快照版本，调用者不得把未知当成空。
- `set_paused()`：保留相关结果但不自动创建承接执行；不取消已经执行的任务。`forget()` 清除观察证据时保留必要的禁止自动承接记录。

插件注册早于 SessionStore 恢复，不得在 `register()` 内直接扫描会话。注册后等待 ready；热加载检查运行时已就绪状态。订阅、线程与控制处理须通过现有 `add_plugin_disposer()` 或登记面归属插件；仅从 `register()` 返回 disposer 不会登记清理。卸载先撤销自动推进许可，再解除订阅。

通用持久事实位于 `data/executions/runtime.json`。计划重启通过封存的调度记录恢复原任务与交付关系，运行中的后台工具返回取消；非计划退出后未完成后台工作明确记录 lost，不因内存清单为空而被认为完成。相关事实无法持久确认时停止自动判定，不将未知状态转为成功。详见[计划重启与任务恢复](planned-restart.md)。

Task 的 `execution_id` 标识一次实际领取；完成提交和续租携带该身份，重复完成不得重复执行 output 路由。异步启动需取得 Supervisor 确认，投递携带稳定 `async_id/delivery_id`、来源执行、目标 generation 及 boot 身份。preempt 继续采用文本前缀消费，同时携带逐条 delivery ID；输入落库确认与承接任务完成是两个不同阶段。更新这组协议时需要同时更新 Supervisor 与 Engine，不能在运行中只替换一侧。

Goal 的业务接口、预算、评审和续轮策略位于 IDE 插件；见 [会话 Goal](tools_and_evolution.md#会话-goalide-插件)。Discord 的 `!goal` 位于独立的 `adapters/discord/extensions/ide_goal.py`，仅经 HTTP 调用 IDE API，不导入插件实现。适配器主入口只负责通用扩展分发；确认卡先于普通历史处理，未确认命令不触发 Agent，IDE 缺失或停用也不回退为聊天。Web 事件仍使用已有全局 WebSocket；插件事件 payload 必须自带 session_id，因为插件总线不传外层事件对象。

### nodes face（engine + supervisor 进程）

插件声明节点，Paradox 式覆盖语义：**插件声明 > engine/system_nodes/ > config/nodes/**。声明即生效，卸载插件自动回落到文件来源。

```python
# 命令式（register(ctx) 或 wants_context 的 handler 构造里）
nodes = ctx.contributions.get("nodes")
if nodes is not None:
    nodes.register({"id": "my.node", "type": "ai", "name": "My Node", "prompt": "..."})

# 声明式（PLUGIN_META）
PLUGIN_META = {
    ...,
    "nodes": [
        {"id": "my.node", "type": "ai", "name": "My Node", "prompt": "..."},
        {"file": "nodes/other.yaml"},   # 包内文件引用，id 缺省取文件名
    ],
}
```

- 声明 dict 与节点 YAML 同构（kind/type/name/prompt/tool_access/...），解析复用 `load_node` 同一条路径。
- 同 id 声明压过内核默认与用户文件；两个不同插件声明同 id 拒绝（与 routes face 冲突策略一致），同插件重声明（重载）替换。
- 声明损坏（解析失败）时回退文件来源并告警，不会静默摧毁同名节点。
- 消费端：`load_node`（dispatch/task_router）、supervisor `/v1/admin/config/nodes` 清单（source 标记 `plugin`，附带声明者插件名）。
- `PLUGIN_META.processes` 照常生效：节点只在插件实际加载的进程里可见。

### 会话操作注册

通过 `PLUGIN_META.web.slots` 声明脚本。宿主在以下三个位置提供 `registerAction`，每个位置只挂载一份脚本，不为每一行重复加载：

| `slot` | 位置 | `run` 收到的 `target` |
|---|---|---|
| `message_actions` | Web 主会话的提问或最终回复的右键菜单及「⋯」 | `{ sessionId, channel, title, conversationTitle, anchor }` |
| `session_item_actions` | 聊天侧栏已保存会话的右键菜单或「更多操作」 | `{ sessionId, channel, title }` |
| `session_browser_actions` | 设置 → 系统 → 会话数，右上方工具栏 | 无 |
| `session_browser_item_actions` | 会话浏览中各渠道会话的右键菜单或「更多操作」 | `{ sessionId, channel, title }` |

各位置使用独立的 `slot_id`，可以引用同一份脚本。脚本的默认导出在挂载时调用 `registerAction` 一次。示例：

```js
export default function mount({ registerAction, api }) {
  registerAction({
    label: '刷新索引',
    description: '根据已保存的消息更新本会话的索引。',
    confirmLabel: '确认刷新',
    async run({ target, signal }) {
      await api.request(`/plugins/my_index/${encodeURIComponent(target.sessionId)}`, { method: 'POST', signal });
      return { message: '索引已更新。', refresh: true };
    },
  });
}
```

- 可选 `fileExtension`（例如 `.json`）启用单文件选择，`options` 为 `{字段名: 复选框标题}`，初始均勾选。确认后 `run` 收到 `{ target, file, values, signal, download }`。上传可将 `file` 直接作为 `api.request` 的 `body`，不要自行读取登录凭据。
- `download(path, filename, mime, ticketPath?)` 从当前实例 `/v1` 下的相对接口下载，校验响应类型。桌面端应在 `run` 中直接调用，以便打开另存为窗口。Android 直连只接受原生端已支持的文件格式，不允许插件写入指定路径。
- 可选的 `ticketPath` 必须是 `/plugins/<插件名>/download`。普通 Web 直连时，宿主改为向 `path` 发送已认证的 POST，取得 JSON `{ticket}` 后通过表单向 `ticketPath` 提交一次性凭证，由浏览器接收文件。插件必须自行限制凭证的有效期、用途和使用次数，下载响应须携带 `Content-Disposition: attachment`。桌面、安卓和实例中继仍使用原来的 GET。
- 返回 `message` 显示结果，`refresh: true` 刷新会话浏览列表，或返回 `openSession: { session_id, conversation_key, channel: 'web' }` 增量加入并打开 Web 主会话。失败时抛出错误，宿主保留表单以便重试。
- 插件加载后，宿主自动注册可用的客户端操作，不再读取旧版脚本开关。远程客户端仍按 `pin_host_assets.py` 的审核清单校验脚本。卸载插件或离开当前位置会撤销注册并中止尚未完成的客户端请求；已经由服务器完成的操作不会回滚。

- 可选 `preview(target, signal)` 返回 `{ text, version }`。宿主显示预览，成功后才允许确认，并把结果作为 `preview` 传给 `run`。设置 `danger: true` 可突出显示删除操作。消息操作返回 `refresh: true` 刷新当前会话历史。
- `session_actions` 的消息操作提交 `anchor`（`role` 和 `message_id`，实时消息可改用 `source_inbound_seq` 或 `llm_request_id`）。首次请求只预览，再次请求附加 `version` 才执行。服务端核对会话状态、文件版本和工具调用边界。分叉复用 `session_transfer` 的消息过滤和附件复制代码，不要求同时启用其路由。截断成功后发送 `history_replaced` 通知其他客户端刷新。

### 侧栏分组插槽

`sidebar_grouping` 在挂载时调用 `data.registerGrouping(el, { label, groupBy, create, createLabel })`，在 `destroy` 中调用返回的注销函数。`groupBy(row)` 返回组名，空值表示不分组。可选的 `create(name, source, signal)` 返回要打开的 Web 会话。提供 `createLabel` 后，未显示组标题的已绑定会话可通过菜单执行同一操作。宿主按插件优先级选择第一项可用策略。相同组名出现至少两次时才显示组标题。组内会话与侧栏各项均按最近活动时间排列，组的位置取决于最近活动的成员。没有可用的分组策略时保留原始列表。`session_actions` 使用 `workspaceName` 分组；新建只提交来源会话 ID 与工作区名，由服务端核对并复制当前绑定，不接受客户端指定的目录。

### 子会话分组与只读导航

`child_session_groups` 在聊天区顶部挂载。脚本从 `data.sessionId`、`data.isChildSession` 判断当前视图，可在 `el` 里画进度摘要，通过 `data.publishGroups(el, rows)` 一次发布该插槽的完整分组，保留返回的注销函数并在 `destroy` 时调用。每次发布替换前一次结果，旧注销函数不影响新结果。`rows` 的结构如下：

```ts
Array<{
  sessionId: string; // 父会话
  groups: Array<{
    id: string; label: string; detail: string; active: boolean;
    counter?: string; // 侧栏第二行右侧的短计数，detail 只写左侧摘要
    parentMemberId?: string; // 嵌套组填写同一会话内上级成员的 sessionId，根组省略
    open: () => void;
    // 提供 status 时显示状态点，detail 用于悬停提示和读屏；否则直接显示 detail。
    members: Array<{ sessionId: string; label: string; detail: string; status?: string }>;
  }>;
}>
```

仅 `active` 组在侧栏显示。点击箭头展开成员，点击组名调用 `open`，点击成员打开只读执行记录。已登记的成员按会话 ID 从普通子节点列表和进度行中去重，不按节点名匹配。`header_actions` 的 `data.childGroupIds` 包含本会话已登记的组 ID，包括历史组。插件释放分组后自动恢复普通展示。

面板 `window.__CLONOTH_PANEL__.call('viewChildSession', sessionId)` 和插槽 `api.call('viewChildSession', sessionId)` 只能打开当前会话的成员后代。宿主通过 `/sessions/{id}/children?member_id=…` 校验成员归属并在返回时复核当前会话，再关闭面板并切换到只读记录。普通临时会话不因此禁用输入。此接口不授予面板访问宿主其他 HTTP 路由的权限。

### routes face（supervisor 进程）

```python
routes = ctx.contributions.get("routes")
if routes is not None:
    routes.register(router, mount="sessions", public=False, description="...")
```

- 默认挂在 `/v1/plugins/{owner}` 下；`mount="sessions"` 挂到 `/v1/sessions`。
- `public=True` 明确豁免全局鉴权，只用于确实允许匿名访问的路由。插件面板不需要此选项；其余路由走 `/v1/` 统一鉴权中间件。
- 与 core 端点路径冲突时拒绝挂载（core 优先）。
- 卸载插件时挂载自动摘除（DisposalLedger 归档）。
- 插件通过 `static_router(dir)` 提供 `/web/` 静态资源，保持默认鉴权。宿主使用当前登录凭据读取 HTML、脚本和样式。旧版 `/v1/admin/auth/panel-session` 仅为兼容原有同源客户端保留。新版面板不申请或续期 Cookie。
- 路由插件（如 session_actions、plugin_manager）在 PLUGIN_META 声明 `"wants_context": true`，构造时注册路由；engine 进程无 routes face，构造器取不到即跳过。

### 前端贡献（PLUGIN_META.web）

插件可声明前端贡献，web 前端启动时从 `/v1/plugins` 读取 manifest 消费：

- `panels` 是隔离的 iframe 面板，支持 `slot: "right"` 和 `"settings"`。宿主注入主题和 `window.__CLONOTH_PANEL__`。旧面板需移除对父窗口、令牌、本地存储或直接 `fetch` 的依赖。脚本和样式请使用插件同一 `web/` 目录下的相对路径，复杂模块请预先打包成单文件。`replaces: "files"` 可以按优先级替换右侧文件面板。
- `openEditor(key, params)` 与 `closeEditor(key)` 管理本插件的设置编辑器。保存时调用 `changed()`，其他同插件面板监听 `clonoth:changed`。右侧面板可监听 `clonoth:panel-intent` 并读取 `event.detail`。对话框使用 `await bridge.confirm(message)`、`await bridge.prompt(message)` 和 `await bridge.alert(message)`，其中 `bridge` 是当前面板的 `window.__CLONOTH_PANEL__`。
- `slots`：槽位脚本，`script` 为 ES module 源码（或 `{"file": "client/x.js"}` 引用文件）。上下文 `{ el, data, api, state, events }`；`mode: "replace"` 可接管整个槽位。
- `styles`：全局 CSS（或 `{"file": ...}` 引用）。

槽位脚本宿主服务：`api.call(name, ...)` 调宿主动作注册表（hostActions.ts，core 登记动作一次、插件按名调用），`api.request(path)` 直连后端，`state` 按 slotId 隔离且跨重挂载存活，`events.on(type, fn)` 订阅 supervisor 事件流。

### 进程声明与加载诊断

- PLUGIN_META 可声明 `"processes": ["engine"]` / `["supervisor"]`，不匹配的进程跳过（info 日志，不算失败）。
- PLUGIN_META 的 `name` 建议与条目名一致；不一致时 loader 打警告（管理界面按 meta 名归因）。
- 加载失败记录在 loader 的错误表，插件管理界面展示具体异常。
