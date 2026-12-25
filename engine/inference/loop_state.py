"""推理循环共享状态与上下文持久化辅助。

从 ai_step.py 抽出，供 ai_step、llm_call、pseudo_handlers 共用。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TYPE_CHECKING

from toolbox.registry import ToolRegistry
from providers.base import BaseProvider
from ..node import Node
from ..context_store import save_context_snapshot, write_context_snapshot

if TYPE_CHECKING:
    from ..context import RunContext
    from providers.tool_format import ToolFormatter


# ---------------------------------------------------------------------------
#  辅助函数
# ---------------------------------------------------------------------------

def _short(s: str, n: int) -> str:
    return s if len(s) <= n else s[:n] + "...<truncated>"


def _sanitize_context_id(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", (text or "ctx").strip() or "ctx")[:80]


def _persist_node_context(
    workspace_root: Path,
    session_id: str,
    task_id: str,
    node_id: str,
    messages: list[dict[str, Any]],
    *,
    step_count: int,
    context_ref: str = "",
    last_message_id: str = "",
) -> str:
    # DEPRECATED — Child Session 隔离（Phase D）
    # 本函数仅在 child session 模式关闭时（主节点 + compact dispatch）使用。
    # _persist_ctx 已在 child session 模式下跳过调用。
    # 待 child session 稳定后可删除。
    # [2026-05-07] 快照写入前清理控制流工具历史。
    # 原因：旧 snapshot 路径仍可能保存 finish tool_call/tool_result，后续恢复会造成 native 配对错误。
    # 做法：复用控制流清洗并过滤临时注入；拒绝反馈仍属于可恢复历史。
    # 目的：ConversationStore 与旧 snapshot 两条持久化路径保持同一语义。
    from providers.tool_format import sanitize_control_tool_history
    from engine.conversation_store import is_dynamic_context
    _clean_history = sanitize_control_tool_history(messages)
    _persisted_msgs = [
        m for m in _clean_history
        if not m.get("_ephemeral")
        and (not is_dynamic_context(m) or m.get("id") or m.get("_persisted_dynamic"))
    ]
    # Phase 3 (Session Conversation Store): snapshot version 升至 2，
    # 新增 last_message_id 字段指向 ConversationStore 中最后一条影子写入的消息。
    # messages 数组暂时保留（向后兼容），后续 Phase 可移除。
    snapshot: dict[str, Any] = {
        "version": 2,
        "node_id": node_id,
        "messages": _persisted_msgs,
        "step_count": int(step_count),
    }
    if last_message_id:
        snapshot["last_message_id"] = last_message_id
    if context_ref:
        return write_context_snapshot(workspace_root, context_ref, snapshot)
    context_id = _sanitize_context_id(f"{task_id}_{node_id}")
    return save_context_snapshot(workspace_root, session_id, snapshot, context_id=context_id)


# ---------------------------------------------------------------------------
#  推理循环共享状态
# ---------------------------------------------------------------------------

@dataclass
class _LoopState:
    """推理循环中的共享状态，供各子函数读写。"""

    # ---- 核心引用 ----
    rctx: "RunContext"
    node: Node
    # [provider-registry 2026-05-03] 推理状态只保存通用 provider 接口。
    # 原因：registry 可返回任意 BaseProvider 子类；做法：把类型改为 BaseProvider；
    # 目的：消除循环状态中的硬编码 provider 类型。
    provider: BaseProvider
    registry: ToolRegistry
    run_id: str
    context_ref: str
    runtime_cfg: dict[str, Any]
    streaming: bool

    # ---- 消息与工具 ----
    messages: list[dict[str, Any]]
    system_prompt: list[dict[str, Any]]
    is_block_mode: bool
    openai_tools: list[dict[str, Any]]
    history: list[dict[str, Any]]

    # ---- 附件 ----
    collected_attachments: list[dict[str, Any]]
    tool_produced_attachments: list[dict[str, Any]]

    # ---- 压缩 ----
    compact_threshold: int = 0
    compact_keep_recent: int = 6
    compacted: bool = False
    last_prompt_tokens: int | None = None
    last_usage: dict | None = None  # 最近一次 LLM resp.usage，用于写入 assistant 消息 meta
    response_provider: BaseProvider | None = None  # Actual source, without changing the next step's provider.
    request_history: list[dict[str, Any]] | None = None  # Prepared internal input for diagnostics.

    # ---- LLM 重试 ----
    retry_max: int = 3
    retry_initial_delay: float = 1.0
    retry_max_delay: float = 30.0
    retry_backoff: float = 2.0
    plaintext_retry_count: int = 0
    plaintext_retry_max: int = 2

    # ---- Preempt ----
    preempt_after_step: bool = False
    preempt_inject_info: dict[str, Any] | None = None

    # ---- 流式 ----
    use_stream: bool = False

    # ---- 工具格式 ----
    formatter: ToolFormatter | None = None

    # ---- 已授权的真工具名集合（由 _filter_tool_specs 输出决定）----
    allowed_real_tools: set = field(default_factory=set)
    remote_scope: dict[str, str] = field(default_factory=dict)
    bound_remote_groups: set[str] = field(default_factory=set)
    unscoped_system_content: str | None = None

    # [fix 2026-09-03] 已授权的伪工具名集合（由 build_node_tool_specs 实际注入
    # 的 spec 推导，含 finish 宽免）。None = 不校验（直接构造 _LoopState 的旧调用方）。
    allowed_pseudo_tools: set | None = None

    # ---- Phase 3 (Session Conversation Store): 最近一次 shadow write 的 Message.id ----
    # 由 _shadow_write() 更新，_persist_ctx() 写入 snapshot 的 last_message_id 字段，
    # 为后续 snapshot 瘦身（不再存完整 messages 数组）做准备。
    last_shadow_message_id: str = ""

    # [AutoC 2026-08-22] 插件私有状态空间。按插件名隔离，随 LoopState 生命周期
    # 自动创建和销毁。插件通过 ls.plugin_data.setdefault("my_plugin", {})
    # 读写，无需向 _LoopState dataclass 添加字段。
    plugin_data: dict[str, dict[str, Any]] = field(default_factory=dict)


def snapshot_messages(ls: _LoopState) -> list[dict[str, Any]]:
    """Fork and resume snapshots must not inherit live JSON tool definitions."""
    unscoped = getattr(ls, "unscoped_system_content", None)
    if unscoped is None:
        return ls.messages
    messages = list(ls.messages)
    for index, message in enumerate(messages):
        if message.get("role") == "system":
            messages[index] = {**message, "content": unscoped}
            break
    return messages


def compact_inputs(ls: _LoopState, stored=None) -> dict[str, Any]:
    """Plan against the same rows that the supervisor will validate on resume.

    Live tool calls need not carry their durable IDs, and the provider history
    may omit control messages. Include persisted rows in the digest even if the
    formatter omits them. Entry forks read their own tail, not the parent copy.
    """
    from clonoth_runtime import get_bool

    cfg = getattr(ls, 'runtime_cfg', {}) or {}
    task_id = getattr(ls.rctx, 'task_id', '')
    child = getattr(ls.rctx, 'child_session_id', '')
    store = getattr(ls.rctx, 'conversation_store', None)
    durable = bool(child) or get_bool(cfg, 'engine.child_session.main_session_enabled', True)
    messages = ls.messages
    if durable and store is not None:
        from engine.runner import _message_to_history_dict
        if stored is None:
            stored = store.load(child or ls.rctx.session_id)
        messages = [_message_to_history_dict(m, current_task_id=task_id) for m in stored if m.role != 'system']
    return dict(messages=messages, workspace_root=getattr(ls.rctx, 'workspace_root', None),
                turn_enabled=durable and get_bool(cfg, 'engine.turn_summary.enabled', True),
                active_task_id=task_id if durable else '')


def _persist_ctx(ls: _LoopState, step_count: int) -> str:
    """便捷函数：持久化当前节点上下文快照。

    Phase 3: 将 ls.last_shadow_message_id 传入 snapshot，
    记录 ConversationStore 中最后一条影子写入消息的 ID。

    Child Session 隔离（Phase B）：child session 模式下跳过 snapshot 写入，
    所有消息已实时写入 child session 的 JSONL，不需要冗余 snapshot。
    返回空字符串，task result 中不产生 context_ref。

    Step 2（2026-04-16）：主节点切 ConversationStore 时同样跳过 snapshot。
    engine.child_session.main_session_enabled=true 时，主节点的消息
    同样由 _shadow_write 实时写入 data/conversations/{session_id}.jsonl，
    写 snapshot 是冗余的。flag 关闭时回退到旧行为。
    """
    # A one-shot Dream must not fall back to a full snapshot in legacy mode.
    if (getattr(ls.rctx, 'task_context', None) or {}).get('_dream_run') is True:
        return ""
    # Child Session 模式：消息已实时写入 JSONL，不需要 snapshot
    child_sid = getattr(ls.rctx, 'child_session_id', '')
    if child_sid:
        return ""  # 不产生 context_ref
    # Step 2：主节点 ConversationStore 模式也跳过 snapshot
    try:
        from clonoth_runtime import load_runtime_config
        _rc = load_runtime_config(ls.rctx.workspace_root)
        if bool(_rc.get("engine", {}).get("child_session", {}).get("main_session_enabled", True)):
            return ""
    except Exception:
        pass
    # 旧路径（flag 关闭时的回退）：正常写 snapshot
    return _persist_node_context(
        ls.rctx.workspace_root, ls.rctx.session_id,
        ls.rctx.task_id or ls.run_id or ls.node.id, ls.node.id, snapshot_messages(ls),
        step_count=step_count, context_ref=ls.context_ref,
        last_message_id=ls.last_shadow_message_id,
    )


def _build_loop_state(
    *,
    rctx: "RunContext",
    node: Any,
    provider: Any,
    registry: Any,
    run_id: str,
    context_ref: str,
    runtime_cfg: dict[str, Any],
    streaming: bool,
    messages: list[dict[str, Any]],
    system_prompt: list[dict[str, Any]],
    is_block_mode: bool,
    openai_tools: list[dict[str, Any]],
    history: list[dict[str, Any]],
    collected_attachments: list[dict[str, Any]],
    tool_produced_attachments: list[dict[str, Any]],
    formatter: Any,
    allowed_real_tools: set,
    allowed_pseudo_tools: set | None = None,
    remote_scope: dict[str, str] | None = None,
) -> _LoopState:
    """Construct the loop state, resolving retry/compact parameters from config.

    Why: the parameter-resolution block (get_int/get_float defaults for compact
    thresholds, retry backoff, plaintext retry) was inlined in run_ai_node.
    How: keep the exact same defaults here and return the state object.
    Purpose: the entry function states its inputs, not its config plumbing.
    """
    from clonoth_runtime import get_int, get_float

    return _LoopState(
        rctx=rctx,
        node=node,
        provider=provider,
        registry=registry,
        run_id=run_id,
        context_ref=context_ref,
        runtime_cfg=runtime_cfg,
        streaming=streaming,
        messages=messages,
        system_prompt=system_prompt,
        is_block_mode=is_block_mode,
        openai_tools=openai_tools,
        history=history,
        collected_attachments=collected_attachments,
        tool_produced_attachments=tool_produced_attachments,
        formatter=formatter,
        allowed_real_tools=allowed_real_tools,
        remote_scope=dict(remote_scope or {}),
        allowed_pseudo_tools=allowed_pseudo_tools,
        compact_threshold=get_int(runtime_cfg, "engine.compact.threshold_tokens", 100_000, min_value=0),
        compact_keep_recent=get_int(runtime_cfg, "engine.compact.keep_recent", 6, min_value=2, max_value=50),
        compacted=False,
        last_prompt_tokens=None,
        retry_max=get_int(runtime_cfg, "engine.retry.max_retries", 3, min_value=0, max_value=10),
        retry_initial_delay=get_float(runtime_cfg, "engine.retry.initial_delay_sec", 1.0, min_value=0.1, max_value=60.0),
        retry_max_delay=get_float(runtime_cfg, "engine.retry.max_delay_sec", 30.0, min_value=1.0, max_value=300.0),
        retry_backoff=get_float(runtime_cfg, "engine.retry.backoff_multiplier", 2.0, min_value=1.0, max_value=10.0),
        plaintext_retry_count=0,
        # 改动：plaintext retry 默认值从 2 → 3，与 retry_max（LLM 报错重试）对齐，
        # 给模型更多机会自行修正未调 finish 的问题。
        plaintext_retry_max=get_int(runtime_cfg, "engine.plaintext_retry_max", 3, min_value=0, max_value=10),
        preempt_after_step=False,
        preempt_inject_info=None,
        use_stream=streaming,
    )
