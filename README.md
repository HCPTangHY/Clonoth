<div align="center">

<img src="docs/assets/logo.png" width="360" />

# Clonoth

</div>

Clonoth 是一个模块化、可扩展的多平台 AI Agent 框架。面向长期运行的 Agent 服务场景，将任务调度、模型推理、平台接入、工具调用、技能注入和记忆管理拆分为独立模块。

## 架构概览

Clonoth 采用 Supervisor + Engine + Bot Adapter 的多进程架构。

- **Supervisor** 负责进程管理、会话管理、任务路由、审批策略、事件记录、计划任务和管理接口。
- **Engine** 负责执行 AI 节点，包括上下文构建、模型调用、工具调用、Hook 执行、记忆处理、上下文压缩和节点切换。
- **Bot Adapter** 负责接入外部平台，例如 Discord 和 QQ，并将平台消息转换为 Clonoth 的会话与任务请求。
- **SDK** 为外部调用方提供客户端、回调、审批和事件路由等封装。

这种拆分方式使平台接入、运行时控制和模型执行可以独立演进，也便于在不同部署环境中按需组合。

## 核心特性

### Provider 插件化

`providers` 包提供统一的模型 Provider 接口。`ProviderRegistry` 负责发现和注册 Provider 实现，新增模型后端时通常只需要新增对应的 `providers/*.py` 文件，并按约定暴露实现类。

当前目录中包含 OpenAI、OpenAI Responses、Anthropic、Gemini 等 Provider 相关实现。

### Hook 系统

`engine/hooks` 提供 Hook 系统。Hook 处理器通过 `Handler`、`HookContext` 和 `HookResult` 与执行循环交互，可以在模型调用、工具调用或步骤执行前后插入检查、改写或拦截逻辑。

Hook 系统将运行时策略从主推理流程中拆出，便于测试和维护。

### 外部插件

`plugins` 目录支持外部插件。插件通过 `PLUGIN_META`（自动发现）或 `register(ctx)` 函数（收到 EngineContext 统一注册面入口）注册 hook handler、工具、HTTP 路由和前端贡献（面板/槽位/样式）。示例文件 `plugins/example_hook.py.disabled` 展示了基本协议，去掉 `.disabled` 后缀即可作为插件模板启用；运行时装卸见设置区「插件」管理页。

### 多平台接入

Clonoth 面向多平台 Bot 场景设计。当前项目包含 Discord 管理工具和 QQ/OneBot 相关数据与适配痕迹，平台接入层可以通过 Bot Adapter 将平台事件统一交给 Supervisor 和 Engine 处理。

### 工具系统

`tools` 和 `toolbox` 提供工具注册、运行和上下文支持。工具可以由 Engine 调用，用于文件操作、科学计算、图片处理、Discord 管理、网页读取、MCP 客户端接入等任务。

### 技能系统

`skills` 目录保存可注入的技能说明。技能可以按关键词或常驻策略注入上下文，用于给 Agent 增加特定领域能力、工具使用规范或平台交互规则。

### 记忆系统

Engine 包含记忆提取、记忆存储、上下文压缩和轮次摘要相关模块。记忆系统用于在长期会话中保存用户偏好、项目事实和可复用背景信息。

### 会话标题

网页、桌面端和 Android 共享服务端保存的 Web 会话标题。点击会话标题可以手动修改，修改不会改变侧栏排序。升级前的会话不扫描、不回填，也不会上传客户端的旧标题缓存。未命名的旧会话仍显示 `conv-…` 等会话标识。

在「设置 → 会话标题」中，可以为本实例的新 Web 主会话选择手动命名、截取首条消息（默认 50 字）或模型生成。Discord、OneBot 和子会话不自动命名。模型模式先显示首条消息，首轮回复完成后由独立节点 `system.session_title` 生成一次标题。生成失败时保留原题，等待期间手动修改的标题不会被覆盖。也可以在编辑标题时主动重新生成，这会将首轮问答文本交给该节点配置的模型。

内置插件 `session_title` 负责生成标题，停用后仍可手动修改并同步标题。分叉会话使用“分叉 · 原标题”，导入时沿用导出包内的标题；旧包没有标题时，从导入的首条有效用户消息中截取。

### 会话分叉、截断与工作区分组

内置插件 `session_actions` 为 Web 主会话提供以下操作。网页、桌面和安卓共用同一套入口。

- 在提问或最终回复上单击右键，或点按消息标题栏的「⋯」，选择「从这里分叉」。新会话保留所选消息及此前的历史、可用附件和工作区绑定，不自动重发提问。原会话不变。分叉不会复制审批规则、设备授权或子会话本身。
- 选择「截断对话」时，在提问处会删除该提问及之后的记录，在回复处会保留该回复并删除之后的记录。确认前会显示范围和记录数。截断不能撤销，也不会撤销文件修改、外部消息或工具操作。需要保留原文时，请先分叉或导出。
- 两项操作都以当前保存的历史为准，无法恢复已被压缩替换的原文。请先结束相关任务并处理待审批操作。确认期间历史发生变化时，需要重新选择消息。
- 同一工作区有两个及以上会话时，侧栏自动分组。点击组名可折叠，点击「＋」在组内新建会话。只有一个会话时，保留原会话行和工作区徽章，右键菜单或「更多操作」中可选「在此工作区新建对话」。
- 会话和分组按最近活动时间混合排列。组内会话也按最近活动时间排列，未绑定工作区的会话不分组。

### 会话导入与导出

- 在「设置 → 系统 → 会话数」打开会话浏览，选择右上角「导入会话」并选择 `.clonoth` 文件。
- 在聊天侧栏右键单击会话，或点按会话右侧的「更多操作」，选择「导出会话」。也可以在会话浏览中按渠道筛选，通过每行的「更多操作」导出 Discord、QQ 等渠道的会话。请先结束相关任务和待审批操作，再导出。默认包含附件和子会话，两项均可取消。
- 导入导出由 `session_transfer` 插件提供。插件未加载时，不显示这些操作。
- 网页、桌面和安卓使用同一种 Web 会话。每次导入都创建新的 Web 会话，不覆盖原会话，也不向原频道发送消息。导入后可继续对话，子会话仅供查阅。

会话包未加密，可能包含私密消息、工具参数、工具返回内容和附件。只导入可信来源的文件。取消包含附件仅排除附件文件，不会删除已经写入消息正文的文件内容。导出的内容以当前保留的会话历史为准；已经压缩为摘要的原文、已清理的附件和过期子会话不能恢复。导入不会恢复运行中的任务，也不会带入原会话的审批规则、工作区或设备授权。

服务端限制为每包 512 MiB（压缩前后均检查），实例中继可传输的文件略小于 24 MiB，安卓客户端下载会话包的上限为 24 MiB。较大文件请通过浏览器或桌面客户端直连服务器。导入的附件沿用目标实例的附件清理规则，如需长期保存，请保留会话包。

## 目录结构简表

| 路径 | 说明 |
| --- | --- |
| `engine/` | AI 节点执行核心，包含推理步骤、上下文、记忆、工具调用、Hook 和系统节点。 |
| `supervisor/` | 任务监督层，包含任务路由、会话、审批、安全策略、计划任务和管理 API。 |
| `providers/` | 模型 Provider 实现与 Provider 注册表。 |
| `clonoth_sdk/` | 适配器层 SDK，封装事件路由、审批和回调协议。 |
| `tools/` | 可由 Agent 调用的自定义工具。 |
| `toolbox/` | 工具运行时、注册表、MCP 和技能运行支持。 |
| `skills/` | 技能定义，用于向模型注入领域能力和行为规则。 |
| `plugins/` | 外部 Hook 插件目录。 |
| `adapters/` | 平台适配器（Discord、QQ/OneBot、Web 前端）。 |
| `remote_worker_sdk/` | [远程 Worker 配置与接入](docs/remote_workers.md)，可直连或复用现有 `cln3` 中继。 |
| `config/` | 运行时、节点、工作流和模型路由配置。 |
| `docs/` | 架构设计、集成说明和演进文档。 |

## 快速开始

### 1. 准备环境

需要 Python 3.11 或更高版本。如需 Web 前端，还需要 Node.js 18+ 和 npm。

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -U pip
python -m pip install -r requirements.txt
```

### 2. 配置环境变量

复制 `.env.example` 为 `.env`，填入 LLM Provider 的 API Key 和端点：

```bash
cp .env.example .env
```

最小可运行配置只需填写三个变量：

```env
OPENAI_BASE_URL=https://api.openai.com/v1
OPENAI_API_KEY=sk-your-key-here
OPENAI_MODEL=gpt-4o-mini
```

支持任意 OpenAI 兼容端点（本地 Ollama、代理服务等）。其他 Provider（Anthropic、DeepSeek、Gemini）的配置见 `.env.example` 中的注释。

### 3. 准备运行配置

```bash
mkdir -p data
cp config.example.yaml data/config.yaml
cp policy.example.yaml data/policy.yaml
```

三份配置文件的职责：

- **`.env`**：环境变量，存放 API Key 等敏感信息。不提交到仓库。
- **`data/config.yaml`**：Provider 选择、模型、base URL。支持 `${ENV_VAR}` 引用环境变量。不提交到仓库。
- **`data/policy.yaml`**：安全策略（文件读写权限、命令执行审批规则）。
- **`config/runtime.yaml`**：Engine 运行时参数（步数限制、上下文压缩阈值、worker 数量等）。可提交到仓库。

`data/config.yaml` 默认通过 `${OPENAI_BASE_URL}` 等引用 `.env` 中的变量，通常无需额外编辑。

### 4. 构建 Web 前端（可选）

```bash
cd adapters/web/frontend
npm ci
npm run build
cd ../../..
```

Supervisor 启动后会自动挂载 `adapters/web/frontend/dist/` 到 `/web/` 路径。如果不需要 Web 界面，可跳过此步。

### 5. 启动服务

```bash
python main.py
```

Supervisor 默认监听 `127.0.0.1:8765`。可通过环境变量修改：

```env
CLONOTH_HOST=0.0.0.0
CLONOTH_PORT=8765
```

启动后访问 `http://localhost:8765/web/` 进入 Web 界面。

生产环境建议使用 systemd、PM2 等进程管理器。如果使用 PM2，根目录的 `ecosystem.config.js` 会自动选用 `.venv/bin/python`，并在 `.env` 配置了 `DISCORD_TOKEN` 时自动纳入 `clonoth-discord`。首次启动或修改环境变量后请执行：

```bash
pm2 startOrReload ecosystem.config.js --update-env && pm2 save
```

（注意：`pm2 restart xxx --update-env` 只刷新当前 shell 环境变量，不会重新读取 `ecosystem.config.js` 内的 `env` 块；统一使用 `startOrReload` 可避免配置不生效或手敲 `pm2 start` 产生重名/多实例冲突。）

### 6. 一步部署（快捷命令）

以上步骤合并为一条命令：

```bash
python3.11 -m venv .venv && \
. .venv/bin/activate && \
python -m pip install -U pip && \
python -m pip install -r requirements.txt && \
cp .env.example .env && \
( cd adapters/web/frontend && npm ci && npm run build ) && \
echo "编辑 .env 填入 API Key，然后运行 .venv/bin/python main.py（或 pm2 startOrReload ecosystem.config.js --update-env && pm2 save）"
```

### 7. 运行测试

```bash
pytest
```

### 环境变量参考

| 变量 | 用途 | 默认值 |
| --- | --- | --- |
| `OPENAI_BASE_URL` | 全局 LLM API 端点 | `https://api.openai.com/v1` |
| `OPENAI_API_KEY` | 全局 LLM API Key | 无（必填） |
| `OPENAI_MODEL` | 全局默认模型 | `gpt-4o-mini` |
| `ANTHROPIC_API_KEY` | Anthropic Provider Key | fallback 到全局 |
| `DEEPSEEK_API_KEY` | DeepSeek Provider Key | fallback 到全局 |
| `GEMINI_API_KEY` | Gemini Provider Key | fallback 到全局 |
| `CLONOTH_HOST` | Supervisor 监听地址 | `127.0.0.1` |
| `CLONOTH_PORT` | Supervisor 监听端口 | `8765` |
| `CLONOTH_LOG_LEVEL` | 日志级别 | `info` |
| `CLONOTH_ADMIN_TOKEN` | Admin API 认证 token | 自动生成 |

## 详细文档

更多设计和集成说明见 `docs/` 目录：

- [架构说明](docs/architecture.md)
- [Bot 集成指南](docs/bot_integration.md)
- [工具系统](docs/tools_and_evolution.md)
- [插件系统](docs/plugin-system.md)
- [Skill 系统](docs/skills.md)
- [配置说明](docs/configuration.md)

## 扩展入口

- 新增模型后端：在 `providers/` 中新增 Provider 实现，并接入 `ProviderRegistry` 约定。
- 新增 Hook：实现 `Handler`，通过 Hook 注册表注册到对应 Hook 点。
- 新增外部插件：在 `plugins/` 中创建插件文件，声明 `PLUGIN_META` 或提供 `register(ctx)` 函数。
- 新增工具：在 `tools/` 或 `toolbox/` 的约定位置实现工具，并完成注册。
- 新增技能：在 `skills/` 中添加技能说明文件，并配置触发策略。

## 许可

请以仓库中实际提供的许可文件为准。
