"""Task 路由 mixin —— 处理 task 完成后的统一分发逻辑。"""
from __future__ import annotations

import copy
import json
import logging
import queue
import re
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any

from clonoth_runtime import get_bool, get_int, get_str, load_runtime_config

from ._helpers import _now
from .types import Task, TaskKind, TaskStatus


log = logging.getLogger(__name__)


@dataclass
class PostCompletionWork:
    """Frozen payload for non-critical work after a task completion is routed.

    Why: outbound_message must become visible as soon as the critical route has
    merged branch history and appended the user reply. How: copy the completed
    task and its task-scoped message snapshot before the supervisor lock is
    released, then let a background worker run hooks and turn-summary creation.
    Purpose: preserve memory extraction and turn summaries without keeping bot
    event polling blocked behind their I/O and preprocessing.
    """

    task: Task
    route_session_id: str
    session_generation: int
    task_messages: list[Any] = field(default_factory=list)


def _message_to_turn_summary_dict(message: Any) -> dict[str, Any]:
    """Convert a task message into the history shape used for summary input.

    Why: post-completion work now receives a frozen task-message snapshot from
    the completion critical section instead of reloading ConversationStore later.
    How: accept both Message objects and serialized dictionaries, then copy role,
    content, metadata, tool calls, and native tool-result pairing fields into the
    same shape runner uses. Purpose: one sanitizer protects LLM replay and
    system.turn_summarizer input while the summary path stays I/O-free.
    """
    if isinstance(message, dict):
        d: dict[str, Any] = {
            "role": str(message.get("role") or "unknown"),
            "content": message.get("content") or "",
        }
        meta: dict[str, Any] = {}
        raw_meta = message.get("_meta") if isinstance(message.get("_meta"), dict) else message.get("meta")
        if isinstance(raw_meta, dict):
            meta.update(raw_meta)
        source_task_id = str(message.get("source_task_id") or "").strip()
        if source_task_id:
            meta.setdefault("source_task_id", source_task_id)
        if meta:
            d["_meta"] = meta
        message_type = str(message.get("message_type") or "").strip()
        if message_type:
            d["message_type"] = message_type
        if isinstance(message.get("tool_calls"), list) and message.get("tool_calls"):
            d["tool_calls"] = copy.deepcopy(message.get("tool_calls"))
        if message.get("tool_call_id"):
            d["tool_call_id"] = str(message.get("tool_call_id") or "")
        if message.get("name"):
            d["name"] = str(message.get("name") or "")
        return d

    d = {"role": getattr(message, "role", "unknown"), "content": getattr(message, "content", "") or ""}
    meta = dict(message.meta) if isinstance(getattr(message, "meta", None), dict) else {}
    source_task_id = str(getattr(message, "source_task_id", "") or "").strip()
    if source_task_id:
        meta.setdefault("source_task_id", source_task_id)
    if meta:
        d["_meta"] = meta
    message_type = str(getattr(message, "message_type", "") or "").strip()
    if message_type:
        d["message_type"] = message_type
    if getattr(message, "tool_calls", None):
        d["tool_calls"] = list(message.tool_calls)
    if getattr(message, "tool_call_id", ""):
        d["tool_call_id"] = str(message.tool_call_id)
    if getattr(message, "name", ""):
        d["name"] = str(message.name)
    return d


def _format_task_messages_for_turn_summary(messages: list[Any]) -> str:
    """Format task messages for system.turn_summarizer without control-tool plumbing."""
    # [2026-11-02] Why: tool_format 已迁到 providers 包，engine.inference.tool_format
    # 只是历史残留名；审计确认 supervisor 仍引用旧路径。How: 直接指向 providers。
    # Purpose: 保留单一实现来源，避免 engine 包内别名未来被删除后摘要路径崩溃。
    from providers.tool_format import sanitize_control_tool_history
    from engine.conversation_store import is_dynamic_context

    # [2026-05-07] 轮摘要输入必须跳过 finish 控制流工具历史。
    # 原因：system.turn_summarizer 从 ConversationStore 重新读取任务消息，旧数据中可能已有 finish tool_call/tool_result。
    # 做法：把 Message 转成与 LLM 历史一致的 dict 后复用控制流清洗，再拼接摘要输入。
    # 目的：摘要子任务只看到已交付文本和普通工具结果，不继续传播 finish 协议占位内容。
    from engine.compact_budget import DEFAULT_TURN_LOG_LIMIT, fit_turn_log
    cleaned = sanitize_control_tool_history([
        _message_to_turn_summary_dict(message) for message in messages
        if not is_dynamic_context(message)
        and (message.get('role') if isinstance(message, dict) else message.role) != 'system'
    ])

    parts: list[tuple[str, str]] = []
    for msg in cleaned:
        content = msg.get("content") or ""
        if not isinstance(content, str):
            content = str(content)
        tool_calls = msg.get("tool_calls")
        if isinstance(tool_calls, list) and tool_calls:
            # [AutoC 2026-07-03] 只保留工具名称，不渲染完整参数 JSON。
            # 原因：旧代码输出 `[tool_call] execute_command {"command":"..."}` 格式，
            # 导致 summarizer LLM 复刻工具调用而非生成摘要，反复触发
            # unauthorized tool call 直到被 zombie-reaper 收割。
            # 做法：普通工具只记名称；finish/ask 保留 text 参数（交付内容）。
            call_lines: list[str] = []
            for call in tool_calls:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") if isinstance(call.get("function"), dict) else {}
                name = str(call.get("name") or function.get("name") or "").strip()
                if name in ("finish", "ask"):
                    raw_args = call.get("arguments") if "arguments" in call else function.get("arguments", {})
                    if isinstance(raw_args, str):
                        try:
                            raw_args = json.loads(raw_args)
                        except (json.JSONDecodeError, TypeError):
                            pass
                    if isinstance(raw_args, dict):
                        _text = str(raw_args.get("text") or "").strip()
                        if _text:
                            call_lines.append(f"[delivered via {name}] {_text}")
                            continue
                    call_lines.append(f"[used tool: {name}]")
                elif name:
                    call_lines.append(f"[used tool: {name}]")
            if call_lines:
                content = "\n".join(part for part in [content, *call_lines] if part)
        role = 'tool' if msg.get('message_type') in ('tool_result', 'tool_result_attachment') else msg.get('role', 'unknown')
        parts.append((role, re.sub(r'<<<TOOL_CALL>>>.*?<<<END_TOOL_CALL>>>', '[tool call omitted]', content, flags=re.DOTALL)))
    header = '=== COMPLETED TASK LOG (read-only, do NOT continue) ===\n\n'
    footer = '\n\n=== END OF LOG ==='
    return header + fit_turn_log(parts, DEFAULT_TURN_LOG_LIMIT - len(header) - len(footer)) + footer


def _summary_text(task: Task, plan: dict[str, Any]) -> str:
    from engine.compact import _format_compact_summary
    body = (task.result or {}).get('result') or {}
    text = str(body.get('text') or '').strip()
    if plan.get('_compact_mode') == 'stage':
        # Match the acceptance threshold of completed turn summaries.
        return text if len(text) >= 50 else ''
    return _format_compact_summary(text)


def _compact_overflow(task: Task) -> bool:
    action = task.result or {}
    return 'compact_input_overflow' in str(action.get('error') or (action.get('result') or {}).get('error') or '')


def _report_compact_failure(state, sid: str, detail: str) -> None:
    from engine.compact import record_compact_failure
    log.warning('compact failed for session %s: %s', sid, detail)
    record_compact_failure(sid)
    state.eventlog.append(
        session_id=sid, component='supervisor', type_='system_notice',
        payload={
            'level': 'warning', 'title': '上下文压缩失败', 'subsystem': 'compact',
            'text': f'{detail}。已记录失败次数，连续失败后将暂停自动压缩。',
        },
    )


def commit_compact_locked(state, sid: str, plan: dict[str, Any], summary: str = '', caller: Task | None = None) -> dict[str, Any]:
    """One guarded store operation for auto, tool and API compaction, including model-free L2."""
    from engine.compact import record_compact_success
    mode = plan.get('_compact_mode', 'full')
    branch = caller if caller and caller.input.get('branch_session_id') else None
    if not summary and mode != 'snip':
        raise ValueError('empty compaction result')
    try:
        result = state._apply_compact_via_conv_store_locked(
            sid, summary, keep_recent=int(plan.get('_compact_keep_recent', 6)),
            threshold_tokens=int(plan.get('_compact_threshold_tokens') or 256000),
            compress_count=int(plan.get('_compact_compress_count') or 0),
            has_active_branch=branch is not None, caller_branch_task=branch,
            boundary_id=str(plan.get('_compact_boundary_id') or ''),
            boundary_fp=str(plan.get('_compact_boundary_fp') or ''),
            range_digest=str(plan.get('_compact_range_digest') or ''), compact_input=plan,
        )
    except Exception:
        log.exception('compact write failed for %s', sid)
        result = {'before': 0, 'after': 0, 'error': 'compact_write_failed'}
    result['compact_mode'] = mode
    if not result.get('error') and result['after'] < result['before']:
        record_compact_success(sid)
    elif result.get('error') in {
        'anchor_missing_or_range_changed', 'range_changed', 'segment_count_changed',
        'span_task_anchor_missing', 'span_out_of_range',
    }:
        # A concurrent rewrite invalidated this plan. Replan without penalizing the model.
        result['skipped'] = True
    else:
        error = result.setdefault('error', 'no_reduction')
        detail = {'compact_write_failed': '压缩结果写入失败', 'no_reduction': '压缩后消息数量未减少'}.get(error, error)
        _report_compact_failure(state, sid, detail)
    return result


def _callback_entry_node_locked(state, sid: str, origin_id: str, caller_node: str = "", *, work_id: str = "") -> str:
    """Use the current binding, or a same-session source for this callback only."""
    bound = state.sessions[sid].entry_node_id.strip()
    if bound:
        return bound
    source = state.tasks.get(origin_id)
    if source is not None:
        if source.input.get("_system_task") or state._route_session_id_for_task_locked(source) != sid:
            return ""
        return (source.node_id or "").strip()
    # A watched origin may survive a restart only in the execution snapshot.
    runtime = getattr(state, "execution_runtime", None)
    row = runtime._tasks.get(origin_id) if runtime else None
    if row:
        if row.get("is_system_task") or row.get("session_id") != sid:
            return ""
        return (row.get("node_id") or "").strip()
    if work_id and origin_id:
        work = state._async_tools.get(work_id)
        if (work and work.get("task_id") == origin_id and work.get("session_id") == sid
                and work.get("target_generation") == (state._current_session_generation_locked(sid) or 1)):
            return (work.get("callback_node_id") or "").strip()
        return ""
    return caller_node.strip()


# ---------------------------------------------------------------------------
#  Exact compact write-back helpers (module level on purpose)
#
#  Why: 精确写回的每一步都要同时被 TaskRouterMixin 的真实例和测试里的
#  SimpleNamespace（只绑定了少量 bound method）调用。How: 新增步骤全部写成
#  模块级函数，self 只负责串联调用。Purpose: 不新增 self._xxx 方法，老测试
#  （SimpleNamespace + types.MethodType）不用改。
#
#  契约（见 tests/test_compact_range_sync.py）：
#  - host system 行（role == "system"，任务终结通知/错误/取消等）不是压缩对象：
#    永远原样保留在原位，不进 span 索引空间、不参与 digest/锚点比较。
#  - span / 索引一律表达在「非 system 视图」上；base_count 等游标仍是 raw 行数。
# ---------------------------------------------------------------------------

_COMPACT_SUMMARY_HEADER = (
    "[Below is a structured summary of the previous conversation; "
    "the original context has been compacted]"
)
_COMPACT_SNIP_HEADER = "[Task summary — original messages snipped]"


def _compact_role(message: Any) -> str:
    """Return the role of a stored Message or a history dict."""
    if isinstance(message, dict):
        return str(message.get("role") or "")
    return str(getattr(message, "role", "") or "")


def _compact_is_host_system(message: Any) -> bool:
    """Return True for host-only rows (persisted notices, errors, cancellations).

    Why: system rows are host metadata that is never replayed to the model and
    never sent to the compactor. How: identify them by role. Purpose: every
    compact rewrite preserves them verbatim, filters them out of digest/anchor
    validation, and keeps base_count in raw row positions.
    """
    return _compact_role(message).strip().lower() == "system"


def _compact_non_system(messages: list[Any]) -> list[Any]:
    """Return the compression view of a raw row list (system rows removed)."""
    return [m for m in messages if not _compact_is_host_system(m)]


def _compact_removed_task_ids(rows: list[Any]) -> list[str]:
    """Collect the task ids a replaced range stands for (P6.5 metadata)."""
    from engine.compact import _message_meta, _source_task_id_from_message_like

    tids: set[str] = set()
    for row in rows:
        tid = _source_task_id_from_message_like(row)
        # compact_summary 不是真实 task，只继承它记过的 compressed_task_ids。
        if tid and tid != "compact_summary":
            tids.add(tid)
        old = _message_meta(row).get("compressed_task_ids")
        if isinstance(old, list):
            tids.update(str(c) for c in old if c)
    return list(tids)


def _compact_plan_row(span: dict[str, Any]) -> Any:
    """Materialize one replacement row (fresh id, so branches never share ids)."""
    from datetime import datetime, timezone
    from uuid import uuid4

    from engine.conversation_store import Message, MessageType

    return Message(
        id=str(uuid4()),
        role="user",
        content=str(span.get("content") or ""),
        message_type=str(span.get("message_type") or MessageType.SUMMARY),
        created_at=datetime.now(timezone.utc).isoformat(),
        source_task_id=str(span.get("source_task_id") or ""),
        meta=dict(span.get("meta") or {}),
    )


def _compact_plan_rows(plan: Any, ns_msgs: list[Any]) -> list[Any] | None:
    """Return the exact non-system rows a plan replaces, or None if out of range."""
    spans = plan.get("spans") if isinstance(plan, dict) else None
    if not isinstance(spans, list) or not spans:
        return None
    rows: list[Any] = []
    prev_end = 0
    for span in spans:
        try:
            start, end = int(span.get("start", -1)), int(span.get("end", -1))
        except (TypeError, ValueError):
            return None
        if start < prev_end or end <= start or end > len(ns_msgs):
            return None
        rows.extend(ns_msgs[start:end])
        prev_end = end
    return rows


def _compact_plan_matches(plan: Any, raw_msgs: list[Any]) -> bool:
    """True when the plan still addresses the exact rows it was built from.

    Why: parent, entry branch and child session must never receive a rewrite of
    rows that changed after the plan was built. How: require the spans to fit
    the non-system view and re-digest the whole non-system prefix the planner
    anchored. Purpose: one immutable-range check for every target session.
    """
    from engine.compact import compact_range_digest

    if not isinstance(plan, dict):
        return False
    ns_msgs = _compact_non_system(raw_msgs)
    if _compact_plan_rows(plan, ns_msgs) is None:
        return False
    prefix_end = int(plan.get("prefix_end") or 0)
    if prefix_end <= 0 or prefix_end > len(ns_msgs):
        return False
    digest = str(plan.get("digest") or "")
    if digest and compact_range_digest(ns_msgs[:prefix_end]) != digest:
        return False
    return True


def _compact_apply_plan(raw_msgs: list[Any], plan: dict[str, Any]) -> list[Any]:
    """Rewrite raw rows exactly as the plan says, keeping host system rows.

    Why: parent, entry branch and child session must receive the identical
    rewrite. How: spans are half-open indices in the non-system view; unselected
    gaps stay untouched, each span collapses into its replacement rows (plus the
    preserved genuine user inputs when the span asks for them), and every
    role="system" row is emitted where it already was. Purpose: one pure
    function produces all three target histories.
    """
    from engine.compact_selection import is_genuine_user_input

    spans = list(plan.get("spans") or [])
    out: list[Any] = []
    ns_index = 0
    span_index = 0
    for raw in raw_msgs:
        if _compact_is_host_system(raw):
            out.append(raw)
            continue
        while span_index < len(spans) and ns_index >= int(spans[span_index]["end"]):
            span_index += 1
        span = spans[span_index] if span_index < len(spans) else None
        if span is not None and int(span["start"]) <= ns_index < int(span["end"]):
            if ns_index == int(span["start"]):
                for _ in range(int(span.get("rows", 1) or 0)):
                    out.append(_compact_plan_row(span))
            # Emit retained rows in place so a host notice cannot move past a follow-up.
            if span.get('keep_users') and is_genuine_user_input(raw):
                out.append(raw)
        else:
            out.append(raw)
        ns_index += 1
    return out


def _compact_plan_from_removed(
    removed_msgs: list[Any], ns_msgs: list[Any], summary: str, preserve_users: bool,
) -> tuple[dict[str, Any] | None, str]:
    """Build the default full-summary plan for an exact raw removed range.

    Returns (plan, "") or (None, error_code). The summary row lands on the first
    replaced run (as before); later runs, if any, are only dropped.
    """
    from engine.compact import compact_range_digest
    from engine.conversation_store import MessageType

    removed_ids = {id(m) for m in removed_msgs}
    runs: list[list[int]] = []
    start = -1
    for index, message in enumerate(ns_msgs):
        replaced = id(message) in removed_ids
        if replaced and start < 0:
            start = index
        elif not replaced and start >= 0:
            runs.append([start, index])
            start = -1
    if start >= 0:
        runs.append([start, len(ns_msgs)])
    replaced_rows = [m for m in ns_msgs if id(m) in removed_ids]
    if not runs or not replaced_rows:
        return None, "range_empty"
    content = _COMPACT_SUMMARY_HEADER + "\n\n" + str(summary or "")
    meta = {"compressed_task_ids": _compact_removed_task_ids(replaced_rows)}
    plan_spans: list[dict[str, Any]] = []
    for index, (run_start, run_end) in enumerate(runs):
        plan_spans.append({
            "start": run_start,
            "end": run_end,
            "rows": 1 if index == 0 else 0,
            "content": content,
            "message_type": MessageType.SUMMARY,
            "source_task_id": "compact_summary",
            "meta": dict(meta),
            "keep_users": bool(preserve_users and index == 0),
        })
    prefix_end = max(run_end for _, run_end in runs)
    return {
        "spans": plan_spans,
        "prefix_end": prefix_end,
        "digest": compact_range_digest(ns_msgs[:prefix_end]),
        "mode": "preserve_users" if preserve_users else "summary",
    }, ""


def _compact_plan_from_spans(
    spans_raw: Any, mode: str, summary: str, ns_msgs: list[Any],
    *, boundary_id: str = "", boundary_fp: str = "", range_digest: str = "",
) -> tuple[dict[str, Any] | None, str]:
    """Validate planner spans and build the exact L2 snip / L3 stage plan.

    `_compact_spans` entries are [start, end, task_id, text], half-open indices
    into the non-system view, ordered and non-overlapping. Fail safe: shape,
    order, range, task anchors and the recorded range digest are all validated
    before a single row is written. Returns (plan, "") or (None, error_code).
    """
    from engine.compact import (
        _message_id_value,
        _source_task_id_from_message_like,
        compact_message_fingerprint,
        compact_range_digest,
    )
    from engine.conversation_store import MessageType

    if not isinstance(spans_raw, (list, tuple)) or not spans_raw:
        return None, "spans_missing"
    total = len(ns_msgs)
    parsed: list[dict[str, Any]] = []
    prev_end = 0
    for item in spans_raw:
        if not isinstance(item, (list, tuple)) or len(item) != 4:
            return None, "span_malformed"
        start, end, task_id, text = item
        if (isinstance(start, bool) or isinstance(end, bool)
                or not isinstance(start, int) or not isinstance(end, int)):
            return None, "span_malformed"
        if start < 0 or end <= start or end > total or start < prev_end:
            return None, "span_out_of_range"
        prev_end = end
        parsed.append({
            "start": start, "end": end,
            "task_id": str(task_id or ""), "text": str(text or ""),
        })
    stage = mode == "stage"
    last_index = len(parsed) - 1
    for index, span in enumerate(parsed):
        if span["text"]:
            continue
        if stage and index == last_index:
            # 活跃任务的 stage span 不预生成文本：用本次传进来的 stage 摘要补上。
            filled = str(summary or "")
            if not filled.strip():
                return None, "stage_summary_missing"
            span["text"] = filled
            continue
        return None, "span_text_missing"
    plan_spans: list[dict[str, Any]] = []
    for index, span in enumerate(parsed):
        rows = ns_msgs[span["start"]:span["end"]]
        row_task_ids = [_source_task_id_from_message_like(row) for row in rows]
        task_id = span["task_id"]
        if task_id and task_id not in row_task_ids:
            # 并发改写/插入会打乱索引：task 锚点对不上就整条拒绝。
            return None, "span_task_anchor_missing"
        if not task_id:
            task_id = next(
                (tid for tid in reversed(row_task_ids) if tid and tid != "compact_summary"), "",
            )
        plan_spans.append({
            "start": span["start"],
            "end": span["end"],
            "rows": 1,
            "content": _COMPACT_SNIP_HEADER + "\n" + span["text"],
            "message_type": MessageType.SUMMARY,
            "source_task_id": task_id,
            "meta": {"compressed_task_ids": _compact_removed_task_ids(rows)},
            "keep_users": bool(stage and index == last_index),
        })
    # 无锚点时 planner 仍会记下整段前缀的 digest：它就是本次替换的不变式。
    prefix_end = max(span["end"] for span in parsed)
    digest = compact_range_digest(ns_msgs[:prefix_end])
    if range_digest and digest != range_digest:
        return None, "range_changed"
    boundary = ns_msgs[prefix_end - 1]
    if boundary_id and _message_id_value(boundary) != boundary_id:
        return None, "anchor_missing_or_range_changed"
    if boundary_fp and compact_message_fingerprint(boundary) != boundary_fp:
        return None, "anchor_missing_or_range_changed"
    return {
        "spans": plan_spans,
        "prefix_end": prefix_end,
        "digest": digest,
        "mode": mode,
    }, ""


def _compact_branch_tail_for_prefix(
    branch_msgs: list[Any], base_count: int, parent_msgs: list[Any], prefix_count: int,
) -> list[Any]:
    """Return the branch tail rows a partial running-task compact needs flushed.

    Why: when the summarized prefix reaches into the entry branch tail, the old
    "whole completed segments" rule cannot produce that exact range. How: require
    the branch base to still match the parent prefix (concurrency guard), then
    take tail rows up to and including the raw row that completes `prefix_count`
    non-system rows. Purpose: the parent then holds exactly the prefix the
    compactor saw, and base_count still advances by raw row count.
    """
    from engine.compact import compact_message_fingerprint

    try:
        prefix_count = int(prefix_count or 0)
        base_count = int(base_count or 0)
    except (TypeError, ValueError):
        return []
    if prefix_count <= 0 or base_count < 0:
        return []
    if len(branch_msgs) < base_count:
        return []
    parent_body = _compact_non_system(parent_msgs)
    base_body = _compact_non_system(branch_msgs[:base_count])
    parent_non_system = len(parent_body)
    if prefix_count <= parent_non_system or len(base_body) != parent_non_system:
        return []
    for index, (base_row, parent_row) in enumerate(zip(base_body, parent_body)):
        if compact_message_fingerprint(base_row) != compact_message_fingerprint(parent_row):
            log.warning(
                "compact branch pre-flush skipped: branch base differs from parent at row %d",
                index,
            )
            return []
    need = prefix_count - parent_non_system
    tail: list[Any] = []
    for row in branch_msgs[base_count:]:
        tail.append(row)
        if not _compact_is_host_system(row):
            need -= 1
            if need <= 0:
                return tail
    # 分支尾段凑不满规划前缀：不并任何行，让锚点校验把这次写回拒掉。
    return []


class TaskRouterMixin:
    """提供 _route_completed_task_locked 及其子路由方法。

    运行时 self 是 SupervisorState 实例，可以访问
    self.tasks / self._event_task_snapshot / self.append_outbound_message 等。
    """

    # ------------------------------------------------------------------ #
    #  后置工作队列
    # ------------------------------------------------------------------ #

    def _ensure_post_completion_worker(self) -> None:
        """Lazily start the background worker that runs completion hooks.

        Why: memory extraction hooks and turn-summary task creation should not
        delay outbound_message visibility. How: create one daemon worker and a
        queue on first use, protected by the existing supervisor lock during
        initialization. Purpose: keep the critical completion route short without
        dropping existing post-completion features.
        """
        if getattr(self, "_post_completion_worker_started", False):
            return
        if not hasattr(self, "_post_completion_queue"):
            self._post_completion_queue = queue.Queue()
        worker = threading.Thread(
            target=self._post_completion_worker_loop,
            daemon=True,
            name="post-completion-worker",
        )
        self._post_completion_worker_started = True
        self._post_completion_worker = worker
        worker.start()

    def _enqueue_post_completion_work(self, work: PostCompletionWork | None) -> None:
        """Queue non-critical completion work after the caller releases _lock."""
        if work is None:
            return
        self._ensure_post_completion_worker()
        self._post_completion_queue.put(work)

    def _post_completion_worker_loop(self) -> None:
        """Drain queued post-completion work without blocking outbound polling."""
        while True:
            work = self._post_completion_queue.get()
            try:
                self._post_completion_work(work)
            except Exception as exc:
                log.warning("post completion work failed for task %s: %s", getattr(work.task, "task_id", "")[:12], exc)
            finally:
                self._post_completion_queue.task_done()

    # ------------------------------------------------------------------ #
    #  统一路由入口
    # ------------------------------------------------------------------ #

    def _route_session_id_for_task_locked(self, task: Task) -> str:
        """Return the session that user-visible routing should use for a task."""
        # [Fork/Merge 2026-05-12] branch task 的运行 session 与用户会话 session 分离。
        # 原因：entry task 在 branch 上运行，但 outbound、hook 和 adapter 查询仍应落到主 session。
        # 做法：优先读取 finalize 写入的 _route_session_id，其次读取 parent_session_id。
        # 目的：没有 branch_session_id 的旧 task 保持原 session_id 行为。
        return str(
            task.input.get("_route_session_id")
            or task.input.get("parent_session_id")
            or task.session_id
            or ""
        )

    def _merge_branch_transcript_locked(self, parent_session_id: str, branch_session_id: str) -> int:
        """Append branch transcript records into parent transcript, rewriting session_id.

        Returns number of records merged.
        """
        from pathlib import Path
        import json
        transcript_dir = Path(self.workspace_root) / "data" / "transcripts"
        branch_path = transcript_dir / f"{branch_session_id}.jsonl"
        if not branch_path.exists():
            return 0
        parent_path = transcript_dir / f"{parent_session_id}.jsonl"
        count = 0
        try:
            with open(branch_path, "r", encoding="utf-8") as bf:
                lines = bf.readlines()
            with open(parent_path, "a", encoding="utf-8") as pf:
                for line in lines:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                        # Rewrite session_id so snip_history and summary write-back
                        # can find the record under the parent session.
                        rec["session_id"] = parent_session_id
                        pf.write(json.dumps(rec, ensure_ascii=False) + "\n")
                        count += 1
                    except json.JSONDecodeError:
                        continue
            if count:
                log.info("Merged %d transcript records from %s → %s", count, branch_session_id, parent_session_id[:12])
                # [2026-05-25] 用后即焚：合并成功后删除 branch transcript 源文件
                try:
                    branch_path.unlink()
                except Exception:
                    pass
        except Exception as e:
            log.warning("Failed to merge branch transcript %s: %s", branch_session_id, e)
        return count

    def _finalize_branch_task_locked(self, task: Task, *, merge: bool) -> str:
        """Merge and clean an entry branch task once; return the routing session id."""
        parent_session_id = str(task.input.get("parent_session_id") or "").strip()
        branch_session_id = str(task.input.get("branch_session_id") or "").strip()
        if not parent_session_id or not branch_session_id:
            if (
                merge
                and not task.input.get("_branch_finalized")
                and int(task.input.get("_output_chain_reject_count") or 0) > 0
                and hasattr(self, "_strip_rejected_drafts_in_place_locked")
            ):
                task.input["_branch_finalized"] = True
                self._strip_rejected_drafts_in_place_locked(task.session_id)
            return task.session_id
        task.input["_route_session_id"] = parent_session_id
        if task.input.get("_branch_finalized"):
            if merge:
                self._cleanup_branch_locked(branch_session_id)
            return parent_session_id

        merged_count = 0
        _skip_set = getattr(self, "_skip_merge_sessions", None)
        _no_merge = bool((_skip_set and branch_session_id in _skip_set) or task.input.get("_branch_skipped_merge"))
        if _skip_set is not None:
            _skip_set.discard(branch_session_id)
        if _no_merge:
            task.input["_branch_skipped_merge"] = True
        if merge and not _no_merge:
            try:
                base_count = int(task.input.get("base_count") or 0)
            except Exception:
                base_count = 0
            base_last_id = str(task.input.get("base_last_id") or "").strip()
            orig_base_last_id = str(task.input.get("orig_base_last_id") or "").strip()
            merged_count = self._merge_branch_locked(
                parent_session_id,
                branch_session_id,
                base_count,
                base_last_id=base_last_id,
                orig_base_last_id=orig_base_last_id,
            )
            # [2026-05-19] Merge branch transcript records into parent transcript.
            # Why: engine writes TaskRecord to branch_xxx.jsonl (keyed by task.session_id),
            # but turn_summary and snip_history look up records in the parent transcript.
            # How: append all branch transcript lines to parent transcript file.
            # Purpose: ensure turn summary write-back and snip_history can find the records.
            self._merge_branch_transcript_locked(parent_session_id, branch_session_id)
        # [Fork/Merge 2026-05-12] finalize 标记写入 task.input。
        # 原因：完成、取消、僵尸回收等路径都可能尝试收束同一个入口分支。
        # 做法：用 _branch_finalized 做进程内幂等保护，并记录 merged_count 供调试。
        # 目的：避免重复 merge 或重复删除 branch session。
        task.input["_branch_finalized"] = True
        task.input["_branch_merged_count"] = merged_count
        if merge:
            self._cleanup_branch_locked(branch_session_id)
        return parent_session_id

    def _route_completed_task_locked(self, task: Task) -> None:
        """统一路由入口。根据 result.action 分发。"""
        # [AutoC 2026-05-30] Why: child session 清理曾散落在多个 return
        # 路径，新增路由分支时容易遗漏。How: 外层只负责 try/finally，原路由
        # 逻辑下沉到 inner。Purpose: 所有完成路径共享一个清理出口。
        succeeded = False
        try:
            self._route_completed_task_inner_locked(task)
            succeeded = True
        finally:
            self._cleanup_task_child_session_if_needed(task)
            runtime = getattr(self, "execution_runtime", None)
            if succeeded:
                task.completion_state = "routed"
                if runtime is not None:
                    runtime.routed(task)
            elif runtime is not None:
                runtime.task_changed(task)

    def _route_completed_task_inner_locked(self, task: Task) -> None:
        """执行 task 完成后的实际路由逻辑。"""
        # [AutoC 2026-05-30] Why: _route_completed_task_locked 需要统一 finally
        # 清理，但直接包裹原大方法会造成整体缩进变更。How: 保持原路由主体
        # 缩进不变并移动到 inner。Purpose: 降低重构噪音，便于审查行为差异。
        # ---- 批量 task：优先走统一批量收集 ----
        if task.batch_id:
            self._try_complete_batch_locked(task)
            # 后置记忆提取不对 batch 子 task 触发
            return

        # ---- 压缩 dispatch 结果：compactor 子 task 完成 ----
        if self._is_compact_dispatch_result(task):
            self._apply_compact_result_locked(task)
            return

        # ---- 轮摘要 dispatch 结果：summarizer 子 task 完成 ----
        if self._is_turn_summary_result(task):
            self._apply_turn_summary_result_locked(task)
            return

        action = task.result or {}
        act = str(action.get("action") or "").strip()
        route_session_id = task.session_id

        # system node 失败时发通知（memory_extractor / dream 等）
        _sys_node_id = str(task.node_id or "")
        if _sys_node_id.startswith("system.") and act == "fail":
            _sys_fail_reason = str((action.get("result") or {}).get("error") or action.get("error") or "").strip()
            _sys_labels = {
                "system.memory_extractor": "记忆提取",
                "system.dream": "记忆整理",
                "system.turn_summarizer": "轮摘要",
            }
            _sys_label = _sys_labels.get(_sys_node_id, _sys_node_id)
            log.warning(
                "%s node failed: task=%s error=%s",
                _sys_label, str(task.task_id or "")[:12], _sys_fail_reason[:200] if _sys_fail_reason else "unknown",
            )
            _sys_notice_sid = str(task.session_id or "").strip()
            if _sys_notice_sid:
                self.eventlog.append(
                    session_id=_sys_notice_sid,
                    component="supervisor",
                    type_="system_notice",
                    payload={
                        "level": "warning",
                        "title": f"{_sys_label}失败",
                        "text": f"{_sys_label}节点执行失败，不影响正常对话。",
                        "subsystem": _sys_node_id,
                        "error": _sys_fail_reason[:500] if _sys_fail_reason else None,
                    },
                )

        post_hook_task = task
        if act == "preempted":
            self._route_preempted_locked(task, action)
            return  # preempted 不触发记忆提取，也不 merge branch
        elif act == "dispatch":
            self._route_dispatch_locked(task, action)
        elif act in ("finish", "ask", "reject"):
            # [AutoC 2026-06-08] Why: output chain 会在 finish 后同步创建下游 task，入口分支不能提前收束。
            # How: finish/ask 先交给 _route_finish_locked 判断 output、ask 和 __source__ 语义。
            # Purpose: 只有最终穿透到 __source__ 或旧式离开链路时才 merge/cleanup branch。
            # [AutoC 2026-06-10] Why: reject is also a terminal child action that
            # must be routed before branch finalization. How: include it in this
            # dispatch set and let _route_finish_locked select reject routing.
            # Purpose: output chain QA can resume the entry task instead of falling
            # through without routing.
            self._route_finish_locked(task, action)
            if task.output_chain_entry_task_id:
                _entry_t = self.tasks.get(str(task.output_chain_entry_task_id).strip())
                if _entry_t is not None and self._task_terminal(_entry_t):
                    post_hook_task = _entry_t
                    route_session_id = self._route_session_id_for_task_locked(_entry_t)
                else:
                    return
            elif self._task_terminal(task):
                route_session_id = self._route_session_id_for_task_locked(task)
            else:
                return
        elif act == "fail":
            # [Fork/Merge 2026-05-12] fail 也会结束入口分支。
            # 原因：错误回复应进入主 session，同时保留分支中已产生的上下文。
            # 做法：先 merge/cleanup，再走原 fail 输出。目的：失败路径与成功路径一致。
            route_session_id = self._finalize_branch_task_locked(task, merge=True)
            self._route_fail_locked(task, action)
        elif act == "cancelled":
            if task.cancel_reason == "service_restart" and task.caller_task_id:
                resume = ({"type": "tool_results", "tool_results": [{
                    "name": task.tool_name, "status": "cancelled", "cancelled": True,
                    "raw_inline": "Tool cancelled by service restart; external effects may already have occurred. Check actual state before retrying.",
                    "format": "text"}]}
                    if task.kind == TaskKind.tool else {"type": "child_cancelled", "child_node_id": task.node_id})
                self._resume_caller_or_output_locked(task, resume, {})
                return
            # [Fork/Merge 2026-05-12] engine 主动返回 cancelled 时不输出，但仍收束分支。
            # 原因：cancel 是终态，不应遗留 branch session。做法：只 finalize，不调用输出路由。
            # 目的：符合 finish/cancel 时 merge 回主 session 的架构约束。
            route_session_id = self._finalize_branch_task_locked(task, merge=True)
            persist_cancel = getattr(self, "_persist_cancel_message_locked", None)
            if callable(persist_cancel) and not post_hook_task.input.get("_branch_skipped_merge"):
                persist_cancel(task, action)
        # cancelled → 不做用户输出

        # 若该分支因执行了 reset_conversation 而跳过 merge，则不再对已重置的旧父会话触发记忆提取与轮摘要
        if post_hook_task.input.get("_branch_skipped_merge"):
            return

        # Why: automatic memory extraction is now an engine.builtin supervisor
        # hook handler and must not receive SupervisorState directly. How: build a
        # callback-only context that includes the completed task. Purpose: keep
        # TaskRouterMixin focused on routing while eliminating handler cycles.
        self.hook_registry.fire(
            "on_entry_task_complete",
            self._build_supervisor_hook_ctx(task=post_hook_task, session_id=route_session_id),
        )

        # 后置触发：检查是否需要创建轮摘要任务
        self._maybe_trigger_turn_summary_locked(post_hook_task)

    # ------------------------------------------------------------------ #
    #  dispatch
    # ------------------------------------------------------------------ #

    def _route_dispatch_locked(self, task: Task, action: dict[str, Any]) -> None:
        target = str(action.get("target_node") or "").strip()
        dispatch_input = action.get("dispatch_input") if isinstance(action.get("dispatch_input"), dict) else {}
        dispatch_batch = action.get("dispatch_batch")

        # 标记父 task 正在等待压缩 dispatch
        compact_target_session_id = ""
        if dispatch_input.get("_compact_dispatch"):
            task.input["_compact_dispatch_pending"] = True
            task.input["_compact_keep_recent"] = int(
                dispatch_input.get("_compact_keep_recent", 6)
            )
            task.input["_compact_compress_count"] = int(
                dispatch_input.get("_compact_compress_count", 0) or 0
            )
            task.input["_compact_threshold_tokens"] = int(
                dispatch_input.get("_compact_threshold_tokens", 0) or 0
            )
            # Exact write-back anchors: the planner records the last summarized
            # message plus a digest of the whole summarized range so the result
            # router never replaces concurrent additions or unhandled segments.
            task.input["_compact_boundary_id"] = str(
                dispatch_input.get("_compact_boundary_id") or ""
            )
            task.input["_compact_boundary_fp"] = str(
                dispatch_input.get("_compact_boundary_fp") or ""
            )
            task.input["_compact_range_digest"] = str(
                dispatch_input.get("_compact_range_digest") or ""
            )
            # [AutoC 2026-05-13] Why: compactor results are applied after the
            # caller task is suspended, and caller.session_id may be an entry
            # branch. How: store the explicit parent-first target from engine,
            # falling back to caller parent/session for older actions. Purpose:
            # _apply_compact_result_locked always rewrites the durable session.
            compact_target_session_id = str(
                dispatch_input.get("target_session_id")
                or task.input.get("parent_session_id")
                or task.session_id
                or ""
            ).strip()
            if compact_target_session_id:
                task.input["_compact_target_session_id"] = compact_target_session_id
                active_compactor = self._find_active_compactor_for_target_locked(
                    compact_target_session_id,
                    exclude_caller_id=task.task_id,
                )
                if active_compactor is not None:
                    log.info(
                        "compact coalesce: target=%s already compacting via compactor=%s, suspending caller=%s to wait together",
                        compact_target_session_id,
                        str(active_compactor.task_id or "")[:12],
                        str(task.task_id or "")[:12],
                    )
                    task.status = TaskStatus.suspended
                    task.waiting_for_task_id = active_compactor.task_id
                    task.worker_id = None
                    task.lease_expires_at = None
                    task.updated_at = _now()
                    task.input["_compact_coalesced"] = True
                    self._event_task_snapshot("task_suspended", task)
                    return

            if dispatch_input.get('_compact_mode') == 'snip':
                # The engine has yielded. No child or additional LLM request is needed.
                cr = commit_compact_locked(self, compact_target_session_id, dispatch_input, caller=task)
                self._resume_compact_parent_locked(
                    task, str(action.get('context_ref') or ''), compact_result=cr, success=not cr.get('error'),
                )
                return

        created_child_ids: list[str] = []
        # [Fork/Merge 2026-05-17] Why: descendants of an entry branch should keep
        # branch-local storage but still route user-visible events through the
        # parent session. How: compute the parent route once and propagate it in
        # child task input while leaving task.session_id unchanged. Purpose: child
        # nodes/tools do not call supervisor APIs with a soon-to-be-deleted branch.
        route_parent_session_id = self._route_session_id_for_task_locked(task)
        route_parent_for_child = route_parent_session_id if route_parent_session_id != task.session_id else ""

        # ---- 批量委派（node 或 tool 均可） ----
        if isinstance(dispatch_batch, list) and dispatch_batch:
            batch_id = str(uuid.uuid4())
            for idx, item in enumerate(dispatch_batch):
                item_kind = str(item.get("kind") or "node").strip()
                item_target = str(item.get("target") or "").strip()
                if not item_target:
                    continue

                if item_kind == "tool":
                    _tool_input = {
                        "arguments": item.get("arguments", {}),
                        "call_id": str(item.get("call_id") or ""),
                    }
                    if route_parent_for_child:
                        # [Fork/Merge 2026-05-17] Why: batch tool tasks inherit
                        # the caller branch as runtime session. How: carry the
                        # parent route in input for engine.runner ToolContext.
                        # Purpose: guarded tools and progress route to parent.
                        _tool_input["parent_session_id"] = route_parent_for_child
                    child = self._create_task_locked(
                        session_id=task.session_id,
                        session_generation=task.session_generation,
                        kind=TaskKind.tool,
                        tool_name=item_target,
                        input_data=_tool_input,
                        continuation={},
                        source_inbound_seq=task.source_inbound_seq,
                        caller_task_id=task.task_id,
                        batch_id=batch_id,
                        batch_index=idx,
                    )
                else:
                    _batch_ctx_mode = str(item.get("context_mode") or "accumulate").strip()
                    _batch_ctx_key = str(item.get("context_key") or "").strip() or None
                    _batch_input: dict[str, Any] = {
                        "instruction": str(item.get("instruction") or "").strip(),
                    }
                    if route_parent_for_child:
                        # [Fork/Merge 2026-05-17] Why: batch child nodes can run
                        # under a branch session while emitting progress or tool
                        # approvals. How: pass the durable parent as route metadata.
                        # Purpose: RunContext.emit_event targets the user session.
                        _batch_input["parent_session_id"] = route_parent_for_child
                    if _batch_ctx_key:
                        _batch_input["_context_key"] = _batch_ctx_key

                    # Child Session 隔离（Phase B）：批量委派也走 child session
                    _b_child_sid, _b_is_new = self.get_or_create_child_session(
                        task.session_id, item_target, _batch_ctx_key or "", _batch_ctx_mode,
                    )
                    _batch_input["child_session_id"] = _b_child_sid
                    _batch_input["context_mode"] = _batch_ctx_mode
                    _batch_input["use_context"] = False
                    if _batch_ctx_mode == "fork":
                        _batch_input["fork_from_session_id"] = task.session_id
                    # 审计报告 Step 1（2026-04-16）：删除此处对 _find_last_context_ref_locked
                    # 的 accumulate fallback 注入。engine/runner.py 在 child_session_id
                    # 非空时会无条件清空 context_ref（参见 runner.py:514），此注入永远
                    # 不会被消费。保留只是兼容期死代码，现移除。

                    child = self._create_task_locked(
                        session_id=task.session_id,
                        session_generation=task.session_generation,
                        kind=TaskKind.node,
                        node_id=item_target,
                        input_data=_batch_input,
                        continuation={},
                        source_inbound_seq=task.source_inbound_seq,
                        caller_task_id=task.task_id,
                        batch_id=batch_id,
                        batch_index=idx,
                    )
                created_child_ids.append(child.task_id)

        # ---- 单节点委派 ----
        if not created_child_ids and target:
            _ctx_mode = str(dispatch_input.get("context_mode") or "accumulate").strip()
            _ctx_key = str(dispatch_input.get("context_key") or "").strip() or None
            _single_input: dict[str, Any] = {
                "instruction": str(dispatch_input.get("instruction") or "").strip(),
            }
            if compact_target_session_id:
                # A coalesced caller must never apply its own range to another plan.
                _single_input.update(dispatch_input)
                _single_input['_system_task'] = True
            if route_parent_for_child:
                # [Fork/Merge 2026-05-17] Why: a synchronous child task should be
                # branch-local for merge semantics but parent-routed for events and
                # session tools. How: pass parent_session_id without changing the
                # child task's runtime session. Purpose: avoid hidden branch events.
                _single_input["parent_session_id"] = route_parent_for_child
            if _ctx_key:
                _single_input["_context_key"] = _ctx_key

            # Child Session 隔离（Phase B）：用 child session 替代 context_ref
            # [AutoC 2026-05-13] Why: system.compactor is a child node, but its
            # output must target the parent session when the caller is a branch.
            # How: for compact dispatch only, key the child session and child task
            # under compact_target_session_id. Purpose: compactor bookkeeping and
            # result application stay attached to the durable parent session.
            _dispatch_session_id = compact_target_session_id or task.session_id
            _child_sid, _is_new = self.get_or_create_child_session(
                _dispatch_session_id, target, _ctx_key or "", _ctx_mode,
            )
            _single_input["child_session_id"] = _child_sid
            _single_input["context_mode"] = _ctx_mode
            _single_input["use_context"] = False  # child session 模式不走 _fetch_history
            if _ctx_mode == "fork":
                # fork 模式需要告诉 engine 从哪个 session 复制历史
                _single_input["fork_from_session_id"] = _dispatch_session_id

            # 审计报告 Step 1（2026-04-16）：删除此处单节点 dispatch 的 accumulate/fresh
            # 兼容期 fallback。engine/runner.py:514 在 child_session_id 非空时会无条件
            # 清空 context_ref，accumulate/fresh 两个分支写的值永远不会被消费。

            child = self._create_task_locked(
                session_id=_dispatch_session_id,
                session_generation=task.session_generation,
                kind=TaskKind.node,
                node_id=target,
                input_data=_single_input,
                continuation={},
                source_inbound_seq=task.source_inbound_seq,
                caller_task_id=task.task_id,
            )
            created_child_ids.append(child.task_id)

        # ---- 挂起当前 task ----
        if created_child_ids:
            task.status = TaskStatus.suspended
            task.waiting_for_task_id = created_child_ids[0] if len(created_child_ids) == 1 else None
            task.updated_at = _now()
            self._event_task_snapshot("task_suspended", task)

    # ------------------------------------------------------------------ #
    #  preempted
    # ------------------------------------------------------------------ #

    def _route_preempted_locked(self, task: Task, action: dict[str, Any]) -> None:
        """处理 preempted 结果：保存 context_ref，发射事件，恢复 caller（如有）。"""
        context_ref = str(action.get("context_ref") or "")
        task.preempted_context_ref = context_ref

        # [Fork/Merge 2026-05-17] Why: preempt notifications are user-visible,
        # while task.session_id can be a temporary branch. How: route the event to
        # the parent session when task metadata provides one. Purpose: adapters
        # polling the durable session can observe the preempted task.
        route_session_id = self._route_session_id_for_task_locked(task)
        self.eventlog.append(
            session_id=route_session_id,
            component="supervisor",
            type_="task_preempted",
            payload={
                "task_id": task.task_id,
                "node_id": task.node_id,
                "context_ref": context_ref,
                "session_id": route_session_id,
                "runtime_session_id": task.session_id,
            },
            transient=True,
        )

        # 子节点被 preempt：恢复 suspended 的 caller，注入 child_preempted
        caller_id = (task.caller_task_id or "").strip()
        if caller_id:
            caller = self.tasks.get(caller_id)
            if caller and caller.status == TaskStatus.suspended:
                caller.status = TaskStatus.pending
                caller.waiting_for_task_id = None
                caller.worker_id = None
                caller.lease_expires_at = None
                caller.updated_at = _now()
                caller.input["resume_data"] = {
                    "type": "child_preempted",
                    "child_node_id": str(task.node_id or ""),
                    "context_ref": context_ref,
                }
                caller.input["context_ref"] = str(
                    caller.result.get("context_ref")
                    or caller.input.get("context_ref")
                    or ""
                )
                self._event_task_snapshot("task_resumed", caller)

        # 不输出给用户，不注入 inbound

    # ------------------------------------------------------------------ #
    #  finish / ask / fail
    # ------------------------------------------------------------------ #

    def _route_finish_locked(self, task: Task, action: dict[str, Any]) -> None:
        result = action.get("result") if isinstance(action.get("result"), dict) else {}
        action_type = str(action.get("action") or "finish").strip() or "finish"
        if action_type == "ask":
            if task.input.get("_member_entry") and self._try_resume_entry_with_unconsumed_preempt_locked(task, result):
                return
            return self._route_ask_to_caller_locked(task, result)
        if action_type == "reject":
            return self._route_reject_to_source_locked(task, result)

        output_target = self._node_output_target_locked(str(task.node_id or ""))
        if output_target:
            if output_target == "__source__":
                return self._route_output_chain_to_source_locked(task, result)
            if task.output_chain_entry_task_id and self._try_resume_entry_with_unconsumed_preempt_locked(task, result):
                return
            return self._start_output_chain_task_locked(task, output_target, result)

        return self._route_finish_to_caller_or_user_locked(task, result)

    def _node_output_target_locked(self, node_id: str | None) -> str:
        """Return the node YAML output target used by the Supervisor route."""
        # [AutoC 2026-06-08] Why: output chain 声明位于节点 YAML，但节点运行时不应感知路由拓扑。
        # How: Supervisor 在 finish 后按需读取 Node.output，读取失败或空字段都返回空字符串。
        # Purpose: 无 output 字段的节点完全沿用旧 finish 路由。
        nid = str(node_id or "").strip()
        if not nid:
            return ""
        try:
            from engine.node import load_node
            node = load_node(self.workspace_root, nid)
        except Exception as exc:
            log.warning("output chain: load node %s failed: %s", nid, exc)
            return ""
        return str(getattr(node, "output", "") or "").strip() if node else ""

    def _output_chain_resume_data(self, task: Task, result: dict[str, Any], *, action_type: str = "finish") -> dict[str, Any]:
        """Build the resume payload shared by ordinary finish and output chain finish."""
        # [AutoC 2026-06-08] Why: output chain 的下游和旧 caller 恢复都需要同一份结构化结果。
        # How: 保持原 child_result payload，并继续携带 action_type 兼容既有调用方。
        # Purpose: 新链路不改变普通 finish 的下游可见数据格式。
        return {
            "type": "child_result",
            "child_node_id": str(task.node_id or task.tool_name or ""),
            "result": result,
            "action_type": action_type,
        }

    def _compute_or_inherit_output_chain_meta_locked(self, task: Task) -> dict[str, Any]:
        """Compute entry/source/path metadata for the next output chain task."""
        # [AutoC 2026-06-08] Why: __source__ 必须指向链入口的原始 caller，而不是直接上游。
        # How: 链内任务继承已有元数据；链入口第一次创建下游时记录自身 task_id、caller、route session 和 dispatch origin。
        # Purpose: 最终节点 output=__source__ 时能准确穿透回入口任务的原始调用方。
        current_node = str(task.node_id or "").strip()
        inherited_path = [str(x).strip() for x in (task.output_chain_path or []) if str(x).strip()]
        if inherited_path:
            path = list(inherited_path)
        else:
            path = [current_node] if current_node else []
        entry_task_id = str(task.output_chain_entry_task_id or "").strip() or task.task_id
        source_task_id = str(task.output_chain_source_task_id or "").strip() or str(task.caller_task_id or "").strip() or None
        source_session_id = str(task.output_chain_source_session_id or "").strip() or self._route_session_id_for_task_locked(task)
        dispatch_origin = dict(task.output_chain_source_dispatch_origin or {})
        if not dispatch_origin and isinstance(task.input.get("_dispatch_origin"), dict):
            dispatch_origin = dict(task.input.get("_dispatch_origin") or {})
        depth = int(task.output_chain_depth or max(len(path) - 1, 0))
        return {
            "entry_task_id": entry_task_id,
            "source_task_id": source_task_id,
            "source_session_id": source_session_id,
            "dispatch_origin": dispatch_origin,
            "path": path,
            "depth": depth,
        }

    def _validate_output_chain_target_locked(self, task: Task, target_node_id: str, meta: dict[str, Any]) -> tuple[bool, str]:
        """Validate output chain next target for loops and configured max depth."""
        # [AutoC 2026-06-08] Why: YAML output 配置错误可能形成递归链或过深链路。
        # How: 用 output_chain_path 做循环检测，并从 runtime 读取 max_depth，默认 8 且上限 64。
        # Purpose: 错误配置失败得可见，而不是无限创建任务。
        target = str(target_node_id or "").strip()
        if not target:
            return False, "output chain target is empty"
        path = [str(x).strip() for x in (meta.get("path") or []) if str(x).strip()]
        if target in path:
            return False, f"output chain loop detected: {' -> '.join([*path, target])}"
        runtime_cfg = load_runtime_config(self.workspace_root)
        max_depth = get_int(runtime_cfg, "engine.output_chain.max_depth", 8, min_value=1, max_value=64)
        depth = int(meta.get("depth") or 0)
        if depth + 1 > max_depth:
            return False, f"output chain max depth exceeded: {depth + 1}/{max_depth}"
        return True, ""

    @staticmethod
    def _extract_output_chain_text(result: dict[str, Any]) -> str:
        """Extract raw finish text for the downstream output chain node."""
        # [AutoC 2026-06-09] Why: downstream nodes should receive the raw
        # finish text without any wrapper. AI nodes get context from their
        # system prompt; script nodes get raw text for deterministic checks.
        return str(result.get("text") or "").strip()

    def _result_attachments(self, result: dict[str, Any]) -> list[dict[str, Any]]:
        """Extract finish attachments from result dict.

        Supported shapes:
          1. result["data"]["attachments"]  — data-wrapped result
          2. result["attachments"]           — flat inner result
        """
        data = result.get("data") if isinstance(result.get("data"), dict) else {}
        atts = data.get("attachments") if isinstance(data.get("attachments"), list) else result.get("attachments")
        return list(atts) if isinstance(atts, list) else []

    def _start_output_chain_task_locked(self, task: Task, target_node_id: str, result: dict[str, Any]) -> None:
        """Create the next synchronous output chain task and suspend the current task."""
        # [AutoC 2026-06-08] Why: finish + output 表示同步后处理，当前 task 不能先回到 caller 或用户。
        # How: 创建 fresh child session 的下游 task，并把当前 task 改回 suspended 等待下游完成。
        # Purpose: output chain 中间节点保持调用栈形态，ask/fail/cancel 仍可沿 caller chain 返回。
        meta = self._compute_or_inherit_output_chain_meta_locked(task)
        ok, error = self._validate_output_chain_target_locked(task, target_node_id, meta)
        if not ok:
            # [AutoC 2026-06-08] Why: output 配置校验失败发生在创建下游前，当前 finish 已经不能继续链路。
            # How: 先按旧终态收束入口分支，再复用 fail 路由输出错误或恢复 caller。
            # Purpose: 循环和深度错误不会遗留未清理的 entry branch。
            entry_task = self.tasks.get(str(meta.get("entry_task_id") or "").strip()) or task
            self._finalize_branch_task_locked(entry_task, merge=True)
            return self._route_fail_locked(task, {"error": error})

        target = str(target_node_id or "").strip()
        route_parent_session_id = self._route_session_id_for_task_locked(task)
        child_sid, _ = self.get_or_create_child_session(route_parent_session_id, target, f"output_chain:{task.task_id}", "fresh")
        next_path = [*list(meta.get("path") or []), target]
        next_depth = int(meta.get("depth") or 0) + 1
        child_input: dict[str, Any] = {
            "instruction": self._extract_output_chain_text(result),
            "attachments": self._result_attachments(result),
            # [AutoC 2026-06-09] Why: downstream nodes may need the full
            # result dict (summary, data, attachments) beyond just text.
            "upstream_result": dict(result) if isinstance(result, dict) else {},
            "parent_session_id": route_parent_session_id if route_parent_session_id != task.session_id else "",
            "child_session_id": child_sid,
            "context_mode": "fresh",
            "dispatch_context_mode": "fresh",
            "use_context": False,
            # [AutoC 2026-06-08] Why: 调试和事件消费者需要知道该 task 来自 output chain，而非普通 dispatch。
            # How: 在 input 中写入轻量标记和上游 task/node，Task 字段保存可路由元数据。
            # Purpose: 不影响 engine 协议，同时保留可观测性。
            "_output_chain": True,
            "_output_chain_from_task_id": task.task_id,
            "_output_chain_from_node_id": str(task.node_id or task.tool_name or ""),
        }
        child = self._create_task_locked(
            session_id=task.session_id,
            session_generation=task.session_generation,
            kind=TaskKind.node,
            node_id=target,
            input_data=child_input,
            continuation={},
            source_inbound_seq=task.source_inbound_seq,
            caller_task_id=task.task_id,
            output_chain_entry_task_id=str(meta.get("entry_task_id") or "") or None,
            output_chain_source_task_id=meta.get("source_task_id"),
            output_chain_source_session_id=str(meta.get("source_session_id") or "") or None,
            output_chain_source_dispatch_origin=dict(meta.get("dispatch_origin") or {}),
            output_chain_path=next_path,
            output_chain_depth=next_depth,
        )
        task.status = TaskStatus.suspended
        task.waiting_for_task_id = child.task_id
        task.worker_id = None
        task.lease_expires_at = None
        task.updated_at = _now()
        task.result = dict(task.result or {})
        task.result["_output_chain_waiting_for"] = child.task_id
        self._event_task_snapshot("task_suspended", task)

    def _try_resume_entry_with_unconsumed_preempt_locked(
        self,
        entry: Task,
        result: dict[str, Any],
        *,
        delivery_task: Task | None = None,
    ) -> bool:
        """Preserve an entry/chain leaf's unconsumed input before final routing.

        Deliver the old result once as intermediate output, then resume the same
        task without closing its branch, completing waiters or publishing a candidate.
        """
        if not entry.preempt_requested:
            return False
        if not (str(entry.preempt_message or "").strip() or entry.preempt_attachments):
            return False
        if entry.input.get("_system_task"):
            return False
        if not entry.output_chain_entry_task_id and (entry.caller_task_id or entry.input.get("child_session_id")):
            return False
        # A chain leaf can receive preempt directly. Resume that same task so its
        # input, attachments and receipt IDs stay together; do not publish a candidate.

        route_sid = self._route_session_id_for_task_locked(entry)
        text = str((result or {}).get("text") or "").strip() if isinstance(result, dict) else ""
        atts = self._result_attachments(result) if isinstance(result, dict) else []
        if (text or atts) and not entry.input.get("_member_entry"):
            self.eventlog.append(
                session_id=route_sid,
                component="engine",
                type_="intermediate_reply",
                payload={
                    "node_id": str(entry.node_id or ""),
                    "task_id": entry.task_id,
                    "execution_id": entry.execution_id,
                    "source_inbound_seq": entry.source_inbound_seq,
                    "text": text,
                    "attachments": atts,
                },
            )
        entry.status = TaskStatus.pending
        entry.waiting_for_task_id = None
        entry.worker_id = None
        entry.lease_expires_at = None
        entry.updated_at = _now()
        entry.input["resume_data"] = {"type": "unconsumed_preempt"}
        entry.input.pop("_output_chain_reject_count", None)
        if isinstance(entry.result, dict):
            entry.result.pop("_output_chain_waiting_for", None)
        ctx_ref = str(
            (entry.result or {}).get("context_ref")
            or entry.input.get("context_ref")
            or ""
        ).strip()
        if ctx_ref:
            entry.input["context_ref"] = ctx_ref
        self._event_task_snapshot("task_resumed", entry)
        return True

    def _route_output_chain_to_source_locked(self, task: Task, result: dict[str, Any]) -> None:
        """Route the final output chain result through the original source caller."""
        # [AutoC 2026-06-08] Why: __source__ 表示回到链入口的原始 caller，不是最终节点的直接上游。
        # How: 找到入口 task，完成中间 suspended 等待者，再用入口 task 执行旧式 caller/user 输出。
        # Purpose: coder -> review -> qa 的最终结果只对原始 caller 或用户可见。
        if task.output_chain_entry_task_id and self._try_resume_entry_with_unconsumed_preempt_locked(task, result):
            return
        entry_id = str(task.output_chain_entry_task_id or "").strip()
        entry = self.tasks.get(entry_id) if entry_id else None
        if entry is None:
            return self._route_finish_to_caller_or_user_locked(task, result)
        source_task_id = str(task.output_chain_source_task_id or entry.caller_task_id or "").strip()
        if not source_task_id and self._try_resume_entry_with_unconsumed_preempt_locked(entry, result, delivery_task=task):
            self._complete_output_chain_waiters_locked(final_task=task, entry_task=entry)
            return
        runtime = getattr(self, "execution_runtime", None)
        if runtime is not None:
            runtime.candidate(entry, result, task)
        if entry.input.get("_member_entry"):
            # Internal consumers observe the entry's routed result, not a user
            # outbound. Expose the final output instead of the first draft.
            entry.result["result"] = result
        self._complete_output_chain_waiters_locked(final_task=task, entry_task=entry)
        resume_data = self._output_chain_resume_data(task, result, action_type="finish")
        source_task_id = str(task.output_chain_source_task_id or entry.caller_task_id or "").strip()
        if source_task_id:
            entry.caller_task_id = source_task_id
        source_session_id = str(task.output_chain_source_session_id or "").strip()
        if source_session_id:
            entry.input["_route_session_id"] = source_session_id
        dispatch_origin = dict(task.output_chain_source_dispatch_origin or {})
        if dispatch_origin:
            entry.input["_dispatch_origin"] = dispatch_origin
        self._finalize_branch_task_locked(entry, merge=True)
        # [AutoC 2026-06-09] Why: _finalize_branch_task_locked 内部也会写 _route_session_id（覆盖为 parent_session_id），
        # 在 dispatch_origin 场景下可能与 output chain 的 source_session_id 不一致。
        # How: finalize 之后重新写入 source_session_id 保证穿透目标正确。
        # Purpose: 最终 resume_caller_or_output 使用正确的 route session。
        if source_session_id:
            entry.input["_route_session_id"] = source_session_id
        self._resume_caller_or_output_locked(entry, resume_data, result, action_type="finish", delivery_task=task)
        # [AutoC 2026-06-08] Why: output chain 入口 task 在最初 finish 时被重新挂起，无法再走自己的 finally 清理。
        # How: 等最终结果已经恢复 caller 或注入 dispatch_origin 后，再清理入口的 fresh/fork child session。
        # Purpose: 回调事件仍能携带有效 child_session_id，同时不会泄漏一次性子会话。
        self._cleanup_task_child_session_if_needed(entry)

    def _complete_output_chain_waiters_locked(self, *, final_task: Task, entry_task: Task) -> None:
        """Mark suspended output chain waiters as completed after final source routing."""
        # [AutoC 2026-06-08] Why: output chain 中间 task 只是同步等待者，最终穿透后不应继续保持 suspended。
        # How: 从最终 task 的 caller 链回溯到入口 task，逐个清空 waiting_for_task_id 并标记 completed。
        # Purpose: 活跃任务列表不会残留已经完成的链路中间节点。
        now = _now()
        tid = str(final_task.caller_task_id or "").strip()
        visited: set[str] = set()
        while tid and tid not in visited:
            visited.add(tid)
            waiter = self.tasks.get(tid)
            if waiter is None:
                break
            if waiter.status == TaskStatus.suspended:
                waiter.status = TaskStatus.completed
                waiter.waiting_for_task_id = None
                waiter.worker_id = None
                waiter.lease_expires_at = None
                waiter.updated_at = now
                waiter.result = dict(waiter.result or {})
                waiter.result["_output_chain_completed_by"] = final_task.task_id
                self._event_task_snapshot("task_completed", waiter)
                if waiter.task_id != entry_task.task_id:
                    # [AutoC 2026-06-08] Why: 中间 output chain 节点不会再次经过 complete_task 的 finally。
                    # How: 在标记非入口等待者完成后主动调用统一 child session 清理逻辑，入口延后到最终恢复后清理。
                    # Purpose: fresh output chain 子会话不会泄漏，也不提前删除入口回调需要的 child_session_id。
                    self._cleanup_task_child_session_if_needed(waiter)
            if waiter.task_id == entry_task.task_id:
                break
            tid = str(waiter.caller_task_id or "").strip()

    def _route_ask_to_caller_locked(self, task: Task, result: dict[str, Any]) -> None:
        """Route ask directly to the immediate caller without following output declarations."""
        # [AutoC 2026-06-08] Why: ask 表示当前节点需要直接上游补充信息，不是可继续加工的 finish 产物。
        # How: 使用 child_ask resume payload 恢复 caller；无 caller 时按旧式用户输出收束分支。
        # Purpose: qa ask -> review、review ask -> coder、coder ask -> user 的逐级打回语义成立。
        # [AutoC 2026-06-09] Why: 旧代码对有 caller 的 ask 跳过了 branch finalization，
        # 如果 ask task 同时有 branch_session_id，会导致孤立 branch session。
        # How: 无论是否有 caller，都先 finalize branch（幂等，无 branch 时 no-op）。
        # Purpose: 避免 output chain 中 ask 路径遗留未收束的 branch session。
        self._finalize_branch_task_locked(task, merge=True)
        self._resume_caller_or_output_locked(task, {
            "type": "child_ask",
            "child_node_id": str(task.node_id or task.tool_name or ""),
            "result": result,
            "action_type": "ask",
        }, result, action_type="ask")

    def _route_reject_to_source_locked(self, task: Task, result: dict[str, Any]) -> None:
        """Route reject from an output chain node back to the chain entry."""
        # [AutoC 2026-06-10] Why: reject 表示 output chain 下游拒绝了上游的输出。
        # How: 穿透回链入口 task，清理中间 waiter，用 output_rejected resume 恢复入口。
        # Purpose: 入口节点收到明确的「输出被拒绝」语义，而非模糊的 child_ask。
        entry_id = str(task.output_chain_entry_task_id or "").strip()
        entry = self.tasks.get(entry_id) if entry_id else None
        if entry is None:
            # 不在 output chain 中（不应发生），降级为 ask 路由
            return self._route_ask_to_caller_locked(task, result)
        reject_reason = str(result.get("text") or "").strip()
        runtime_cfg = load_runtime_config(self.workspace_root)
        max_rejects = get_int(runtime_cfg, "engine.output_chain.max_rejects", 3, min_value=1, max_value=20)
        reject_count = int(entry.input.get("_output_chain_reject_count") or 0)
        if reject_count >= max_rejects:
            log.warning(
                "output chain reject limit (%d) reached for entry=%s by node=%s, passing through",
                max_rejects,
                entry.task_id[:12],
                task.node_id,
            )
            upstream_result = (
                dict(task.input["upstream_result"])
                if isinstance(task.input.get("upstream_result"), dict) and task.input.get("upstream_result")
                else {
                    "text": str(task.input.get("instruction") or ""),
                    "attachments": list(task.input.get("attachments") or []) if isinstance(task.input.get("attachments"), list) else [],
                }
            )
            return self._route_output_chain_to_source_locked(task, upstream_result)
        entry.input["_output_chain_reject_count"] = reject_count + 1
        # Try to extract finish tool_call_id from entry task's runtime state.
        # [AutoC 2026-06-10] Why: ai_step must format the reject as the matching
        # finish tool's result, especially in native mode. How: read the persisted
        # runtime tool_call_log from the suspended entry task and keep the latest
        # finish call_id. Purpose: output_rejected can preserve provider tool_call
        # pairing instead of creating an orphan tool result.
        _entry_result = entry.result if isinstance(entry.result, dict) else {}
        _rt_state = _entry_result.get("_runtime_state") if isinstance(_entry_result.get("_runtime_state"), dict) else {}
        _tool_log = _rt_state.get("tool_call_log") if isinstance(_rt_state.get("tool_call_log"), list) else []
        _finish_call_id = ""
        for _log_entry in reversed(_tool_log):
            if isinstance(_log_entry, dict) and _log_entry.get("name") == "finish":
                _finish_call_id = str(_log_entry.get("call_id") or "")
                break

        resume_data = {
            "type": "output_rejected",
            "child_node_id": str(task.node_id or task.tool_name or ""),
            "result": result,
            "action_type": "reject",
            "reject_reason": reject_reason,
            "_finish_tool_call_id": _finish_call_id,
        }
        # 恢复入口 task 本身（不是入口的 caller），让入口节点重新执行。
        if entry.status == TaskStatus.suspended:
            # [AutoC 2026-06-10] Why: _complete_output_chain_waiters_locked marks
            # every suspended waiter up to and including entry as completed. How:
            # switch entry to pending before calling it, so only intermediate
            # output-chain waiters are completed. Purpose: reject can resume the
            # original entry task instead of completing it by accident.
            entry.status = TaskStatus.pending
            entry.waiting_for_task_id = None
            entry.worker_id = None
            entry.lease_expires_at = None
            entry.updated_at = _now()
            entry.input["resume_data"] = resume_data
            entry.input["_last_child_action_type"] = "reject"
            entry.input["context_ref"] = str(entry.result.get("context_ref") or entry.input.get("context_ref") or "")
            self._complete_output_chain_waiters_locked(final_task=task, entry_task=entry)
            self._event_task_snapshot("task_resumed", entry)
        else:
            # entry 不在 suspended 状态，降级为普通 fail
            self._finalize_branch_task_locked(entry or task, merge=True)
            self._route_fail_locked(task, {"error": f"output chain reject but entry not suspended: {reject_reason}"})

    def _route_finish_to_caller_or_user_locked(self, task: Task, result: dict[str, Any]) -> None:
        """Preserve the old finish behavior for nodes without output declarations."""
        # [AutoC 2026-06-08] Why: output chain 必须向后兼容，没有 output 的节点不能改变行为。
        # How: 在旧式离开链路时才 finalize branch，再调用原有 caller/outbound 分发函数。
        # Purpose: 普通 finish、异步 dispatch 回调和系统任务继续使用原路由。
        if self._try_resume_entry_with_unconsumed_preempt_locked(task, result):
            return
        runtime = getattr(self, "execution_runtime", None)
        if runtime is not None:
            runtime.candidate(task, result)
        self._finalize_branch_task_locked(task, merge=True)
        self._resume_caller_or_output_locked(
            task,
            self._output_chain_resume_data(task, result, action_type="finish"),
            result,
            action_type="finish",
        )

    def _route_fail_locked(self, task: Task, action: dict[str, Any]) -> None:
        error = str(action.get("error") or "unknown error").strip()
        # [2026-08-26] 失败落盘：错误同步写入 conversation JSONL（message_type=error）。
        # 此前错误只进 event log（outbound_message），刷新后历史加载时失败轮凭空
        # 消失，schedule 会话更是完全无人可见。写入与 outbound 同一路由 session，
        # 前端历史渲染为错误卡片。
        self._persist_fail_message_locked(task, action, error)
        self._resume_caller_or_output_locked(task, {
            "type": "child_failed",
            "child_node_id": str(task.node_id or task.tool_name or ""),
            "error": error,
        }, {"text": f"[error] {error}"}, action_type="fail")

    def _persist_terminal_system_message_locked(
        self,
        task: Task,
        *,
        message_type: str,
        content: str,
        allow_child: bool = False,
    ) -> None:
        """Append one host-only system notice (error / cancelled) to route session JSONL.

        LLM history assembly filters out role='system', so these rows never enter
        model prompts or affect prompt caching, while Web history hydration can
        faithfully reconstruct why a turn ended.
        """
        try:
            if not content or not content.strip():
                return
            if isinstance(task.input, dict):
                if task.input.get("_system_task"):
                    return
                if task.input.get("_branch_skipped_merge"):
                    return
                if task.input.get("_terminal_notice_persisted"):
                    return
            _node_id = str(task.node_id or task.tool_name or "").strip()
            if _node_id.startswith("system."):
                return
            if not allow_child and (task.caller_task_id or (isinstance(task.input, dict) and task.input.get("_async_dispatch"))):
                return
            route_sid = self._route_session_id_for_task_locked(task)
            if not route_sid:
                return
            from datetime import datetime, timezone
            from pathlib import Path

            from engine.conversation_store import ConversationStore, Message

            store = ConversationStore(Path(self.workspace_root) / "data" / "conversations")
            _meta: dict[str, Any] = {"task_id": task.task_id}
            if _node_id:
                _meta["node_id"] = _node_id
            if task.cancel_reason:
                _meta["cancel_reason"] = task.cancel_reason
            msg = Message(
                id=str(uuid.uuid4()),
                role="system",
                content=content[:4000],
                message_type=message_type,
                created_at=datetime.now(timezone.utc).isoformat(),
                meta=_meta,
                source_node_id=_node_id,
                source_task_id=task.task_id,
            )
            store.append(route_sid, msg)
            if isinstance(task.input, dict):
                task.input["_terminal_notice_persisted"] = True
        except Exception:
            log.exception("persist %s message failed: task=%s", message_type, str(task.task_id or "")[:12])

    def _persist_fail_message_locked(self, task: Task, action: dict[str, Any], error: str) -> None:
        """Append one system/error message to the route session's JSONL."""
        self._persist_terminal_system_message_locked(
            task,
            message_type="error",
            content=error[:4000],
            allow_child=not bool(task.caller_task_id),
        )

    def _persist_cancel_message_locked(
        self,
        task: Task,
        action: dict[str, Any] | None = None,
        *,
        default_reason: str = "",
    ) -> None:
        """Append one system/cancelled message to the route session's JSONL."""
        act_err = str((action or task.result or {}).get("error") or "").strip()
        if task.cancel_reason == "service_restart":
            text = "任务因服务重启中断。"
        elif default_reason:
            text = default_reason
        elif act_err and act_err not in {"task cancelled", "cancelled"}:
            text = f"任务已取消（{act_err}）"
        else:
            text = "任务已手动取消。"
        self._persist_terminal_system_message_locked(
            task,
            message_type="cancelled",
            content=text,
            allow_child=False,
        )

    # ------------------------------------------------------------------ #
    #  统一批量收集
    # ------------------------------------------------------------------ #

    def _try_complete_batch_locked(self, task: Task) -> None:
        """统一批量收集。不区分 tool/node，等同 batch_id 全部终态后打包恢复 caller。"""
        batch_id = task.batch_id
        if not batch_id:
            return

        # 找所有同 batch 的兄弟
        siblings: list[Task] = []
        for t in self.tasks.values():
            if t.batch_id == batch_id and t.session_id == task.session_id:
                siblings.append(t)
        if not siblings:
            return

        # 有任何一个还没结束，等着
        if any(not self._task_terminal(t) for t in siblings):
            return

        # 防止重复恢复（多个兄弟同时完成时可能多次进入这里）
        resume_key = f"batch:{batch_id}"
        for t in self.tasks.values():
            if t.session_id == task.session_id and str(t.input.get("_resume_key") or "") == resume_key:
                return

        # 按 batch_index 排序
        siblings.sort(key=lambda x: x.batch_index)

        # 收集结果
        entries: list[dict[str, Any]] = []
        for t in siblings:
            tr = t.result.get("result") if isinstance(t.result.get("result"), dict) else {}
            act = str(t.result.get("action") or "").strip()

            entry: dict[str, Any] = {
                "kind": t.kind.value,
                "status": act,
            }

            if t.kind == TaskKind.node:
                entry["node_id"] = str(t.node_id or "")
                entry["instruction"] = str(t.input.get("instruction") or "")
                entry["text"] = str(tr.get("text") or "")
            elif t.kind == TaskKind.tool:
                entry["name"] = str(t.tool_name or tr.get("tool_name") or "")
                entry["args"] = dict(tr.get("arguments") or t.input.get("arguments") or {})
                entry["format"] = str(tr.get("raw_format") or tr.get("format") or "json")
                entry["raw_inline"] = str(tr.get("raw_inline") or tr.get("text") or "")
                entry["truncated"] = bool(tr.get("truncated", False))
                entry["ref"] = str(tr.get("ref") or "")

            if act == "fail":
                entry["error"] = str(t.result.get("error") or "")

            atts = tr.get("attachments")
            if isinstance(atts, list):
                entry["attachments"] = atts

            entries.append(entry)

        # 构建摘要
        total = len(entries)
        fail_count = sum(1 for e in entries if e["status"] == "fail")
        summary_parts = [f"Batch finished ({total} tasks)"]
        if fail_count:
            summary_parts.append(f"{fail_count} failed")
        summary_text = ", ".join(summary_parts)

        resume_data: dict[str, Any] = {
            "type": "batch_results",
            "entries": entries,
        }
        self._resume_caller_or_output_locked(
            task, resume_data, {"summary": summary_text},
        )

    # ------------------------------------------------------------------ #
    #  公共：恢复 caller 或输出给用户
    # ------------------------------------------------------------------ #

    def _resume_caller_or_output_locked(
        self,
        task: Task,
        resume_data: dict[str, Any],
        fallback_result: dict[str, Any],
        *,
        action_type: str = "",
        delivery_task: Task | None = None,
    ) -> None:
        """尝试恢复 caller 节点。如果没有 caller，把 fallback_result 输出给用户。"""
        # 优先尝试直接唤醒 suspended 的 caller
        caller_id = (task.caller_task_id or "").strip()
        if caller_id:
            caller = self.tasks.get(caller_id)
            if caller and caller.status == TaskStatus.suspended:
                caller.status = TaskStatus.pending
                caller.waiting_for_task_id = None
                caller.worker_id = None
                caller.lease_expires_at = None
                caller.updated_at = _now()
                # 注入 resume_data 到 caller 的 input 中
                caller.input["resume_data"] = resume_data
                if action_type:
                    # [AutoC 2026-05-31] Why: ask and finish currently resume the
                    # caller through the same code path. How: copy action_type into
                    # resume_data for callers and also into input for cheap
                    # supervisor inspection. Purpose: preserve ask identity for
                    # upcoming topology routing without changing the payload shape.
                    caller.input["_last_child_action_type"] = str(action_type).strip()
                caller.input["context_ref"] = str(caller.result.get("context_ref") or caller.input.get("context_ref") or "")
                # 标记防重复恢复
                if task.batch_id:
                    caller.input["_resume_key"] = f"batch:{task.batch_id}"
                self._event_task_snapshot("task_resumed", caller)
                return

        # Plugin-owned member output goes to ExecutionRuntime.routed, not to
        # the user or the creator of this child session.
        if task.input.get("_member_entry"):
            return

        # 没有 suspended caller
        # [2026-05-28] 新路径：通过 inbound dispatch_origin 回调。
        # 为什么：异步 dispatch 统一走 inbound 后，子任务完成时通过 _dispatch_origin
        #   中记录的 parent_session_id 将结果注入回调用方 session。
        # 怎么改：在旧 _async_dispatch 判断之前新增 _dispatch_origin 检查。
        # 目的：支持新路径的同时保持旧路径向后兼容。
        if task.input.get("_dispatch_origin"):
            self._inject_dispatch_result_via_origin_locked(task, fallback_result)
            # [2026-09-13] fresh/fork dispatch session 不再完成即删。
            # Why: 完成即删导致前端子节点行在会话存续期内变成不可点击的死链，
            # 且刷新前后行为不一致（刷新前灰显死链、刷新后行从侧边栏消失）。
            # How: 保留 session 与 JSONL，交给 _cleanup_stale_sessions_locked 的
            # 24h TTL 统一清理（该路径同时删 registry 与磁盘文件）。
            # Purpose: 完成的子会话在 TTL 内可回看 transcript，前后端行为一致。
            return

        # 旧路径（向后兼容）：异步 dispatch 子任务完成 → 注入 inbound 通知入口节点
        if task.input.get("_async_dispatch"):
            self._inject_async_dispatch_result_locked(task, fallback_result)
            return

        # 系统内部任务（如记忆提取）静默完成，不输出给用户
        if task.input.get("_system_task"):
            return
        if not isinstance(fallback_result, dict):
            fallback_result = {}
        text = str(fallback_result.get("text") or "").strip()
        atts = fallback_result.get("attachments") if isinstance(fallback_result.get("attachments"), list) else None
        # [Fix] finish(text="") 空文本时也产出 outbound_message 事件。
        # 原先 `if text or atts:` 导致空文本 finish 不发事件，
        # Bot 侧 trigger 和 status_msg（含 stream_delta 累积的原始标记预览）永远无法清理。
        # 去掉守卫后，Bot 侧 send_reply 会跳过 Discord 发送但正常执行清理收尾。
        # Keep execution IDs for audit/stream matching. The reply owner is the
        # chain entry, even when a later reviewer delivers the final result.
        producer = delivery_task or task
        # [2026-09-14] Why: output-chain 投递方可能不经 LLM 直接透传 finish
        # （如脚本节点直接转发主节点答复），其 result 没有 response_info，而源头
        # 任务的 result 带着回退审计（fallback notices）。原先只取
        # producer.result 会丢掉 provenance，Discord 的回复说明 embed 永不触发。
        # How: producer 自身有 response_info 时以投递方为准；为空且被路由的
        # 源头任务（task）不是同一对象时，回退取源头的 response_info。
        # Purpose: 链条转发的回复在所有适配器上保留回退/渠道审计可见性。
        _response_info = producer.result.get("response_info")
        if not _response_info and task is not producer:
            _response_info = task.result.get("response_info")
        self.append_outbound_message(
            session_id=self._route_session_id_for_task_locked(task), text=text,
            attachments=atts, source_inbound_seq=task.source_inbound_seq,
            node_id=producer.node_id,
            reply_node_id=task.node_id,
            action_type=action_type,
            # The entry owns the round even if an output-chain reviewer responds.
            defer_notification=bool(task.input.get("_defer_notification")) and action_type != "ask",
            llm_request_id=str(producer.result.get("llm_request_id") or "").strip(),
            task_id=producer.task_id,
            response_info=_response_info,
        )


    # ------------------------------------------------------------------ #
    #  异步 dispatch 结果注入
    # ------------------------------------------------------------------ #

    def _inject_async_dispatch_result_locked(
        self, task: Task, fallback_result: dict[str, Any],
    ) -> None:
        """异步 dispatch 子任务完成后，将结果作为新 inbound 注入 session。

        [Fork/Merge 2026-05-12] 不再自动 preempt running/suspended 入口 task。
        原因：preempt 只能由 adapter 显式 API 触发；内部结果注入应 fork 新分支并发处理。
        做法：始终走 inbound 创建路径。目的：避免内部事件破坏正在运行的入口分支。

        此方法在 self._lock 内调用，不可调用会再次获取 _lock 的公开方法。
        """
        # [AutoC 2026-06-04] Why: dispatch result payloads must be language-neutral
        # and should not store presentation text. How: keep the child finish text and
        # summary as raw fields, then emit caller/child ids as structured metadata.
        # Purpose: the LLM and each client can render their own localized wrapper
        # without parsing or persisting backend-generated Chinese prose.
        result_text = str(fallback_result.get("text") or "").strip()
        caller_node = str(task.input.get("_caller_node_id") or "").strip()
        # [AutoC 2026-06-03] Why: the web callback card needs a stable target for
        # child-session navigation. How: read the child session created for the
        # completed dispatch task from task.input. Purpose: clients do not need to
        # infer the child transcript from localized notification text.
        child_session_id = str(task.input.get("child_session_id") or "").strip()

        result_atts = (
            fallback_result.get("attachments")
            if isinstance(fallback_result.get("attachments"), list)
            else None
        )

        # [Fork/Merge 2026-05-17] Why: async dispatch tasks may originate from a
        # branch, but their completion should inject a new inbound into the parent
        # conversation. How: use the same route helper as outbound/hook paths.
        # Purpose: async results do not target a deleted branch session.
        route_session_id = self._route_session_id_for_task_locked(task)
        session_info = self.sessions.get(route_session_id)
        if not session_info:
            return

        # 检查 session generation 是否过期
        current_gen = self._current_session_generation_locked(route_session_id)
        if task.session_generation and current_gen and task.session_generation != current_gen:
            return

        # 检查 session 是否已被 cancel
        if route_session_id in self._cancelled_sessions:
            return

        runtime = getattr(self, "execution_runtime", None)
        origin_task_id = str(task.input.get("_execution_origin_task_id") or "")
        if runtime is not None and (origin_task_id or self._session_store.is_member(route_session_id)):
            runtime.queue_result(
                delivery_id=f"dispatch:{task.task_id}:{task.execution_id}", work_id=task.task_id,
                origin_task_id=origin_task_id, session_id=route_session_id,
                text=result_text or "(no text result)", attachments=result_atts,
                message_type="dispatch_result", target_generation=current_gen or 1,
                metadata={"child_task_id": task.task_id, "child_node_id": task.node_id,
                          "child_session_id": child_session_id, "caller_node_id": caller_node})
            return

        # [Fork/Merge 2026-05-12] 异步 dispatch 结果不再自动 preempt 入口 task。
        # 原因：新架构规定 preempt 只能由 adapter 显式调用 preempt API 触发，普通 inbound
        # 或内部注入都应通过 fork 分支并发处理。做法：移除 running/suspended 入口任务的
        # 自动 preempt 分支，直接创建 inbound。目的：同一 session 下多个入口分支可并行运行。

        # [AutoC 2026-07-05] 无 branch 模式下优先 preempt running task，避免并发写同一 ConversationStore
        # [2026-09-13] preempt 改为追加语义：多个回调并发到达不再互相覆盖。
        branchless_task = self._is_branchless_running_task_locked(route_session_id)
        if branchless_task is not None:
            # [2026-11-02] 审计修复：异步 dispatch 回调恢复 <dispatch_result> 包装。
            # Why: 生产覆盖后这里退成直接追加裸 result_text，模型无法区分「系统投递的
            # 子任务产物」与用户发言，也让事件 source/子任务元数据契约失效。
            # How: 复用 dispatch_origin 同构的 _format_dispatch_preempt_text（外层标签
            # + 首行 JSON 元数据 + 原文本），追加语义不变。Purpose: 两条回调链路
            # （async_dispatch / dispatch_origin）展示与元数据完全一致。
            self._append_preempt_to_task_locked(
                branchless_task,
                self._format_dispatch_preempt_text(task, fallback_result),
                result_atts,
                source="async_dispatch_result", child_task=task,
            )
            return

        # ---- branch 模式或无 running task：创建 inbound → 新 branch task ----
        conv_key = session_info.conversation_key
        channel = session_info.channel
        msg_id = f"async_dispatch:{task.task_id}"
        entry_node = _callback_entry_node_locked(self, route_session_id, origin_task_id, caller_node)
        if not entry_node:
            log.warning("Skipping async dispatch callback %s: no entry_node_id", task.task_id)
            return

        payload: dict[str, Any] = {
            "entry_node_id": entry_node, "_callback_entry": True,
            "channel": channel,
            "conversation_key": conv_key,
            "message_id": msg_id,
            "text": result_text,
            "message_type": "dispatch_result",
            "caller_node_id": caller_node,
            "child_node_id": task.node_id,
            "child_task_id": task.task_id,
            "child_session_id": child_session_id,
        }
        if result_atts:
            payload["attachments"] = result_atts

        evt = self.eventlog.append(
            session_id=route_session_id,
            component="supervisor",
            type_="inbound_message",
            payload=payload,
        )
        seq = int(evt.get("seq", 0))
        self._apply_inbound_message(seq=seq, session_id=route_session_id, payload=payload)
        self._advance_inbound_cursor()
        self._create_entry_task_for_inbound_locked(
            inbound_seq=seq, session_id=route_session_id, payload=payload,
        )

    # ------------------------------------------------------------------ #
    #  [2026-05-28] 新路径：通过 dispatch_origin 回调结果
    # ------------------------------------------------------------------ #

    def _inject_dispatch_result_via_origin_locked(
        self, task: Task, fallback_result: dict[str, Any],
    ) -> None:
        """dispatch_origin 路径的回调注入。

        [2026-05-28] 异步 dispatch 统一走 inbound 后，子任务完成时通过
        task.input["_dispatch_origin"] 中记录的 parent_session_id 将结果
        作为新 inbound 注入回调用方 session。

        与 _inject_async_dispatch_result_locked 逻辑基本一致，区别在于：
        - 从 task.input["_dispatch_origin"] 读取回调目标
        - 目标是 dispatch_origin.parent_session_id（不是 task 自身的 route session）

        此方法在 self._lock 内调用。
        """
        origin = task.input.get("_dispatch_origin") or {}
        target_session_id = str(origin.get("parent_session_id") or "").strip()
        caller_node = str(origin.get("caller_node_id") or "").strip()
        # [2026-09-13] origin_task_id：派发发生时的父 task id，是三级承接查找的第一键。
        # 为什么：父 task 可能运行在 entry branch 上，旧 branchless 查找够不到它，
        # 导致"父任务还活着却 fork 新分支"的互不可见问题。
        origin_task_id = str(origin.get("origin_task_id") or "").strip()
        # [AutoC 2026-06-03] Why: dispatch_origin callbacks use the same visible
        # callback card as legacy async dispatch. How: keep the child session id from
        # the completed child task input. Purpose: both callback paths support the
        # same structured web jump button.
        child_session_id = str(task.input.get("child_session_id") or "").strip()

        if not target_session_id:
            log.warning(
                "dispatch_origin callback skipped: no parent_session_id in task %s",
                task.task_id[:12],
            )
            return

        session_info = self.sessions.get(target_session_id)
        if not session_info:
            log.warning(
                "dispatch_origin callback skipped: session %s not found for task %s",
                target_session_id[:12], task.task_id[:12],
            )
            return

        # Compare the target's generation, never a child session's counter.
        current_gen = self._current_session_generation_locked(target_session_id)
        target_gen = origin.get("target_generation", task.session_generation)
        if target_gen and current_gen and target_gen != current_gen:
            return
        # 检查 session 是否已被 cancel
        if target_session_id in self._cancelled_sessions:
            return

        # [AutoC 2026-06-04] Why: dispatch_origin callbacks share the new
        # language-neutral dispatch_result contract. How: keep raw child result text
        # and summary separate from caller/child ids. Purpose: this path cannot persist
        # backend-localized notification text while the legacy path has been cleaned.
        result_text = str(fallback_result.get("text") or "").strip()

        result_atts = (
            fallback_result.get("attachments")
            if isinstance(fallback_result.get("attachments"), list)
            else None
        )

        runtime = getattr(self, "execution_runtime", None)
        if runtime is not None and (origin_task_id or self._session_store.is_member(target_session_id)):
            runtime.queue_result(
                delivery_id=f"dispatch:{task.task_id}:{task.execution_id}", work_id=task.task_id,
                origin_task_id=origin_task_id, session_id=target_session_id,
                text=result_text or "(no text result)", attachments=result_atts,
                message_type="dispatch_result", target_generation=target_gen,
                metadata={"child_task_id": task.task_id, "child_node_id": task.node_id,
                          "child_session_id": child_session_id, "caller_node_id": caller_node})
            return

        # [2026-09-13] 三级承接查找：优先 preempt "认识"派发记录的活跃 task
        # （origin task 本身，或带承接标记的 fork task），都不在时才 fork 新
        # inbound 并打标记。preempt 注入为追加语义，多条回调不互相覆盖。
        carrier = self._find_dispatch_callback_carrier_locked(origin_task_id, target_session_id)
        if carrier is not None:
            self._append_preempt_to_task_locked(
                carrier,
                self._format_dispatch_preempt_text(task, fallback_result),
                result_atts,
                source="dispatch_origin_result",
                child_task=task,
            )
            return

        # ---- branch 模式或无 running task：构造 inbound payload 并注入目标 session ----
        conv_key = session_info.conversation_key
        channel = session_info.channel
        msg_id = f"dispatch_origin:{task.task_id}"
        entry_node = _callback_entry_node_locked(self, target_session_id, origin_task_id, caller_node)
        if not entry_node:
            log.warning("Skipping dispatch origin callback %s: no entry_node_id", task.task_id)
            return

        payload: dict[str, Any] = {
            "entry_node_id": entry_node, "_callback_entry": True,
            "channel": channel,
            "conversation_key": conv_key,
            "message_id": msg_id,
            "text": result_text,
            "message_type": "dispatch_result",
            "caller_node_id": caller_node,
            "child_node_id": task.node_id,
            "child_task_id": task.task_id,
            "child_session_id": child_session_id,
        }
        # [2026-09-13] 承接标记：origin task 已终态时 fork 出的入口 task 携带派发者
        # 身份，后续同源回调据此找到它并 preempt 注入，不再各自 fork。
        if origin_task_id:
            payload["_dispatch_owner_root_task_id"] = origin_task_id
        if result_atts:
            payload["attachments"] = result_atts

        evt = self.eventlog.append(
            session_id=target_session_id,
            component="supervisor",
            type_="inbound_message",
            payload=payload,
        )
        seq = int(evt.get("seq", 0))
        self._apply_inbound_message(seq=seq, session_id=target_session_id, payload=payload)
        self._advance_inbound_cursor()
        self._create_entry_task_for_inbound_locked(
            inbound_seq=seq, session_id=target_session_id, payload=payload,
        )

    def _find_dispatch_callback_carrier_locked(
        self, origin_task_id: str, target_session_id: str,
    ) -> Task | None:
        """查找 dispatch 回调的承接 task（三级查找）。须持 self._lock。

        [2026-09-13] Why: 回调必须注入"认识"派发记录的上下文。父 task 活跃时
        派发 tool call 记录就在它眼前；父 task 终态后，带承接标记的 fork task
        的 fork 基准已包含 merge 回来的派发记录。How: ① origin task 本身
        running/pending → 直接返回；② 目标 session 及其活跃 entry branch 上
        input._dispatch_owner_root_task_id 匹配的 running/pending task → 返回
        最早创建的一个；③ 旧格式无 origin_task_id → 退回旧的 branchless
        running 查找保持兼容。Purpose: 同源回调汇入同一承接者，不再各自
        fork 出互不可见的分支。
        """
        origin_task_id = str(origin_task_id or "").strip()
        if origin_task_id:
            t = self.tasks.get(origin_task_id)
            # [2026-11-02] 审计修复：第一层 origin task 直接命中前必须先验证它属于
            # target_session 的规范化路由。Why: 旧实现只查 task 状态，若并行 dispatch
            # 的 origin task 跑在别的会话上，其回调会被注入到本会话的上下文，造成跨会话
            # 上下文污染（把 A 会话的子任务结果交给 B 会话的模型当作自己的派发记录）。
            # How: 用与 preempt 事件相同的路由规则（_route_session_id_for_task_locked）
            # 比对 target_session（入口分支先规范化回父会话），并允许合法承接：分支 task
            # 的 session_id 落在 target 的入口分支集合内，suspended+waiting 仍属于本会话。
            # Purpose: 拒绝跨会话 origin，同时保留 branch / suspended+waiting 承接。
            if (
                t is not None
                and self._dispatch_carrier_route_matches_locked(t, target_session_id)
                and (
                    t.status in (TaskStatus.running, TaskStatus.pending)
                    or (t.status == TaskStatus.suspended and (
                        bool(t.waiting_for_task_id) or t.completion_state == "interrupted"
                    ))
                )
            ):
                return t
            candidate_sids = {
                str(target_session_id or ""),
                *self._entry_branch_ids_for_parent_locked(target_session_id),
            }
            best: Task | None = None
            for task in self.tasks.values():
                if task.session_id not in candidate_sids:
                    continue
                if str(task.input.get("_dispatch_owner_root_task_id") or "").strip() != origin_task_id:
                    continue
                if task.status not in (TaskStatus.running, TaskStatus.pending) and not (
                    task.status == TaskStatus.suspended and (
                        bool(task.waiting_for_task_id) or task.completion_state == "interrupted"
                    )
                ):
                    continue
                if best is None or task.created_at < best.created_at:
                    best = task
            return best
        return self._is_branchless_running_task_locked(target_session_id)

    def _dispatch_carrier_route_matches_locked(
        self, task: Task, target_session_id: str,
    ) -> bool:
        """origin task 是否属于 target_session 的规范化路由（须持 self._lock）。

        [2026-11-02] Why: 回调承接要求「同一个对话路由」，否则会把别的会话的子任务
        结果注入本地上下文。How: 任务侧用 _route_session_id_for_task_locked（分支 task
        通过 _route_session_id / parent_session_id 规范化回父会话），会话侧用
        _route_session_id_for_session_locked（入口分支规范化回父会话），比较两者；
        再要求 task 的运行时 session 就是 target、其规范化路由、或 target 的合法入口
        分支。Purpose: 单点判定跨会话/合法分支承接，避免每条调用链各自复刻规则。
        """
        target = str(target_session_id or "").strip()
        if not target:
            return False
        route_for_task = getattr(self, "_route_session_id_for_task_locked", None)
        task_route = str(route_for_task(task) or "").strip() if callable(route_for_task) else ""
        task_sid = str(getattr(task, "session_id", "") or "").strip()
        task_route = task_route or task_sid
        route_for_session = getattr(self, "_route_session_id_for_session_locked", None)
        target_route = str(route_for_session(target) or "").strip() if callable(route_for_session) else ""
        target_route = target_route or target
        if task_route != target_route:
            return False
        if task_sid in (target, task_route):
            return True
        # 合法承接：task 跑在 target（或其规范化父会话）的入口分支上。
        branch_ids: set[str] = set()
        branches_for_parent = getattr(self, "_entry_branch_ids_for_parent_locked", None)
        if callable(branches_for_parent):
            for pid in (target, target_route):
                branch_ids.update(branches_for_parent(pid))
        return task_sid in branch_ids

    def _format_dispatch_preempt_text(self, task: Task, fallback_result: dict[str, Any]) -> str:
        """构造 preempt 注入用的子任务回调文本（机器标签包裹）。

        [2026-09-13] Why: 回调以 user 角色进入对话，裸自然语言无法与用户发言
        区分，模型可能把子代理结果当作用户提问。How: 对齐 CC 的 tool_result
        通道语义与 Codex 的 contextual user fragment——外层 <dispatch_result>
        标签，首行 JSON 结构化元数据（来源节点、task id、终态动作、指令摘要），
        正文保留子任务结果原文。Purpose: 模型可靠识别这是系统投递的子任务
        产物而非用户发言。
        """
        meta: dict[str, Any] = {}
        node_id = str(task.node_id or "").strip()
        if node_id:
            meta["source"] = node_id
        if task.task_id:
            meta["task_id"] = task.task_id
        meta["status"] = str((task.result or {}).get("action") or "").strip() or "finish"
        instr = str(task.input.get("instruction") or "").strip()
        if instr:
            if len(instr) > 120:
                instr = instr[:120] + "…"
            meta["instruction"] = instr
        text = str(fallback_result.get("text") or "").strip()
        return (
            "<dispatch_result>\n"
            + json.dumps(meta, ensure_ascii=False)
            + "\n" + (text if text else "(no text result)")
            + "\n</dispatch_result>"
        )

    def _append_preempt_to_task_locked(
        self, task: Task, text: str, attachments: list | None, *,
        source: str, child_task: Task | None = None,
    ) -> None:
        """以追加语义向 task 注入 preempt 消息（须持 self._lock）。

        [2026-09-13] Why: preempt 全局语义统一为追加——覆盖式赋值会丢弃引擎
        消费前并发到达的先到消息（子任务回调、异步工具结果、连发 preempt）。
        How: 文本以空行拼接、attachments 列表拼接、preempt_requested 置 True，
        并保持 preempt_requested 事件结构（source + 子任务标识）。Purpose:
        引擎一次轮询消费即可拿到全部未消费回调。
        """
        msg = str(text or "")
        if msg:
            task.preempt_message = (
                f"{task.preempt_message}\n\n{msg}" if task.preempt_message else msg
            )
        if isinstance(attachments, list) and attachments:
            task.preempt_attachments = [*task.preempt_attachments, *attachments]
        task.preempt_requested = True
        try:
            route_sid = str(self._route_session_id_for_task_locked(task) or "").strip() or task.session_id
        except Exception:
            route_sid = task.session_id
        payload: dict[str, Any] = {
            "task_id": task.task_id,
            "session_id": route_sid,
            "has_message": bool(msg),
            "source": source,
        }
        if route_sid != task.session_id:
            payload["runtime_session_id"] = task.session_id
        if child_task is not None:
            payload["child_task_id"] = child_task.task_id
            payload["child_node_id"] = str(child_task.node_id or "")
        self.eventlog.append(
            session_id=route_sid,
            component="supervisor",
            type_="preempt_requested",
            payload=payload,
            transient=True,
        )

    def _is_branchless_running_task_locked(self, session_id: str) -> Task | None:
        """查找直接运行在主 session 上的 running entry task（无 branch 模式）。

        [AutoC 2026-07-05] Why: 无 branch 模式下 task 直接跑在主 session 上，
        异步回调如果再创建 inbound 会导致两个 task 并发写同一个 ConversationStore。
        How: 查 running entry task 且 parent_session_id 为空（无 branch 标志）。
        Purpose: 回调路径据此选择 preempt 而非 inbound。
        """
        task = self._find_running_entry_task_locked(session_id)
        if task is None:
            return None
        # 有 branch 元数据 → 说明是 branch 模式，不需要 preempt
        if str(task.input.get("parent_session_id") or "").strip():
            return None
        return task

    def inject_async_result(self, session_id: str, text: str, attachments: list | None = None, source_task_id: str = "") -> dict[str, Any]:
        """注入异步工具结果到 session。

        [AutoC 2026-07-05] 优先按 source_task_id 精确定位发起异步工具的 task：
        - task_id 匹配且 running → preempt 该 task（无论 branch 还是主 session）
        - 无 branch 模式下按 session 查找 running entry task → preempt
        - 否则 → 创建 inbound（走 branch fork）
        """
        with self._lock:
            session_info = self.sessions.get(session_id)
            if not session_info:
                return {"ok": False, "error": "session not found"}

            result_atts = list(attachments or [])
            runtime = getattr(self, "execution_runtime", None)
            if runtime is not None:
                tracked = runtime._related(runtime._watched | runtime._closed)
                if source_task_id and (source_task_id in tracked or self._session_store.is_member(session_id)):
                    return runtime.queue_result(
                        delivery_id="legacy:" + str(uuid.uuid4()), work_id="",
                        origin_task_id=source_task_id, session_id=session_id, text=text,
                        attachments=[{"path": p} if isinstance(p, str) else p for p in result_atts],
                        metadata={"identity_unverified": True})
                if self._session_store.is_member(session_id):
                    return {"ok": False, "error": "member callback requires source task identity"}
                roots = [tid for tid in runtime._watched
                         if runtime._tasks.get(tid, {}).get("session_id") == session_id
                         and not runtime._tasks[tid].get("is_system_task")]
                if roots:
                    # Legacy callbacks cannot establish which observed execution owns them.
                    # Stop automatic review rather than borrowing an unrelated active task.
                    for tid in roots:
                        runtime._tasks[tid]["identity_unverified"] = True
                    runtime._save()
                    runtime.notify("task", session_id)
                    return {"ok": False, "error": "callback requires stable source and delivery identities"}

            # ---- 策略 1 & 2：三级承接查找（优先原 task 本身 running/pending，其次同源已唤醒的承接 branch task，最后无 branch 模式入口 task） ----
            target_task: Task | None = self._find_dispatch_callback_carrier_locked(source_task_id, session_id)
            if target_task is None:
                target_task = self._is_branchless_running_task_locked(session_id)

            if target_task is not None:
                # [2026-09-13] preempt 统一追加语义，覆盖会丢弃并发到达的先到结果。
                # 结果包 <dispatch_result kind="async_tool"> 标签：与 dispatch 回调同构，
                # 模型可靠识别这是系统投递的工具产物而非用户发言。
                _wrapped = (
                    '<dispatch_result kind="async_tool">\n' + text + '\n</dispatch_result>'
                    if text else text
                )
                self._append_preempt_to_task_locked(
                    target_task, _wrapped,
                    [{"path": p} for p in result_atts] if result_atts else None,
                    source="async_tool_result",
                )
                return {"ok": True, "strategy": "preempt", "task_id": target_task.task_id}

            # ---- 策略 3：创建 inbound（branch 模式且原 task 已结束） ----
            conv_key = session_info.conversation_key
            channel = session_info.channel
            msg_id = f"async_tool_result:{session_id}"
            entry_node = _callback_entry_node_locked(self, session_id, source_task_id)
            if not entry_node:
                return {"ok": False, "error": "callback requires entry_node_id"}

            payload: dict[str, Any] = {
                "entry_node_id": entry_node, "_callback_entry": True,
                "channel": channel,
                "conversation_key": conv_key,
                "message_id": msg_id,
                "text": text,
                # [2026-09-13] 标记为异步工具结果：runner 侧据此包 <dispatch_result>
                # 标签，与用户发言区分（与 dispatch 路径同构）。
                "message_type": "async_tool_result",
            }
            if source_task_id:
                payload["_dispatch_owner_root_task_id"] = source_task_id
            if result_atts:
                payload["attachments"] = [{"path": p} for p in result_atts]

            evt = self.eventlog.append(
                session_id=session_id,
                component="supervisor",
                type_="inbound_message",
                payload=payload,
            )
            seq = int(evt.get("seq", 0))
            self._apply_inbound_message(seq=seq, session_id=session_id, payload=payload)
            self._advance_inbound_cursor()
            self._create_entry_task_for_inbound_locked(
                inbound_seq=seq, session_id=session_id, payload=payload,
            )
            return {"ok": True, "strategy": "inbound"}

    def _find_entry_task_by_status_locked(self, session_id: str, statuses: set) -> Task | None:
        """在 session 中查找指定状态的入口 task。

        入口 task 定义：无 caller、非异步 dispatch 子任务、非系统任务。
        若存在多个符合条件的 task（理论上不应发生），返回最早创建的。
        """
        candidate: Task | None = None
        for t in self.tasks.values():
            if t.session_id != session_id:
                continue
            if t.status not in statuses:
                continue
            # 排除：有 caller 的子任务
            if t.caller_task_id:
                continue
            # 排除：异步 dispatch 子任务自身（旧路径）
            if t.input.get("_async_dispatch"):
                continue
            # [2026-05-28] 排除：通过 inbound dispatch_origin 创建的子任务。
            # 为什么：这类任务是异步委派的执行体，不应被视为用户入口 task。
            if t.input.get("_dispatch_origin"):
                continue
            # 排除：系统内部任务
            if t.input.get("_system_task"):
                continue
            if candidate is None or t.created_at < candidate.created_at:
                candidate = t
        return candidate

    def _find_running_entry_task_locked(self, session_id: str) -> Task | None:
        """在 session 中查找 running 状态的入口 task。"""
        return self._find_entry_task_by_status_locked(session_id, {TaskStatus.running})

    def _find_suspended_entry_task_locked(self, session_id: str) -> Task | None:
        """在 session 中查找 suspended 状态的入口 task。"""
        return self._find_entry_task_by_status_locked(session_id, {TaskStatus.suspended})

    # ------------------------------------------------------------------ #
    #  child session 清理
    # ------------------------------------------------------------------ #

    def _cleanup_task_child_session_if_needed(self, task: Task) -> None:
        """普通子会话由 TTL 回收，自动记忆提取的独立临时会话在终态清理。"""
        if not (task.input.get("_temporary_memory_session") is True
                and task.input.get("_system_task") is True and self._task_terminal(task)):
            return
        child_sid = str(task.input.get("child_session_id") or "")
        if (not re.fullmatch(r"child_[0-9a-f]{12}", child_sid) or child_sid == task.session_id
                or child_sid in self._session_store._registry or child_sid in self.sessions
                or child_sid in self.child_session_map.values() or child_sid in self.conversation_map.values()
                or child_sid in self._task_referenced_session_ids_locked()):
            return
        try:
            self._delete_conversation_session_locked(child_sid)
        except OSError:
            log.warning("Unable to clean temporary memory session %s", child_sid, exc_info=True)

    # ------------------------------------------------------------------ #
    #  压缩 dispatch 结果处理
    # ------------------------------------------------------------------ #

    def _find_active_compactor_for_target_locked(
        self,
        target_session_id: str,
        *,
        exclude_caller_id: str = "",
    ) -> Task | None:
        """Find a live (pending/running) system.compactor task for target_session_id.

        Also cleans up stale _compact_dispatch_pending flags on suspended callers
        whose compactor child is no longer pending or running.
        """
        target = str(target_session_id or "").strip()
        if not target:
            return None

        for other in list(self.tasks.values()):
            if other.task_id == exclude_caller_id:
                continue
            if other.status != TaskStatus.suspended or not other.input.get("_compact_dispatch_pending"):
                continue
            if str(other.input.get("_compact_target_session_id") or "").strip() != target:
                continue
            wait_id = str(other.waiting_for_task_id or "").strip()
            comp = self.tasks.get(wait_id) if wait_id else None
            if comp is None:
                comp = next(
                    (
                        t for t in self.tasks.values()
                        if t.caller_task_id == other.task_id
                        and (t.input.get('_compact_dispatch') or t.node_id == 'system.compactor')
                    ),
                    None,
                )
            if comp is not None and comp.status in (TaskStatus.pending, TaskStatus.running):
                return comp
            # Stale _compact_dispatch_pending whose compactor is no longer active: clear it
            log.warning(
                "compact stale cleanup: clearing orphaned _compact_dispatch_pending on task=%s (compactor=%s status=%s)",
                str(other.task_id or "")[:12],
                str(comp.task_id if comp else wait_id)[:12],
                comp.status.value if comp else "missing",
            )
            other.input.pop("_compact_dispatch_pending", None)
            other.input.pop("_compact_coalesced", None)

        for other in self.tasks.values():
            if (
                (other.input.get('_compact_dispatch') or other.node_id == 'system.compactor')
                and other.status in (TaskStatus.pending, TaskStatus.running)
                and str(other.input.get("_compact_apply_to_session_id") or "").strip() == target
            ):
                return other
        return None

    def _is_compact_dispatch_result(self, task: Task) -> bool:
        """判断是否是 compactor 子 task 的完成事件。"""
        caller_id = (task.caller_task_id or "").strip()
        if caller_id:
            caller = self.tasks.get(caller_id)
            if caller and caller.input.get("_compact_dispatch_pending"):
                return True
        is_compactor = task.input.get('_compact_dispatch') or task.node_id == 'system.compactor'
        if is_compactor and any(
            t.status == TaskStatus.suspended
            and t.input.get("_compact_dispatch_pending")
            and t.waiting_for_task_id == task.task_id
            for t in self.tasks.values()
        ):
            return True

        # [2026-06-06] Why: manual API compact now creates a standalone
        # system.compactor task without a suspended caller. How: recognize the
        # explicit apply target placed on task.input by the API endpoint. Purpose:
        # standalone compact results are routed to ConversationStore instead of
        # falling through normal finish handling.
        apply_to_session_id = str(task.input.get("_compact_apply_to_session_id") or "").strip()
        return bool(apply_to_session_id and is_compactor)

    def _apply_standalone_compact_result_locked(self, task: Task, target_session_id: str) -> None:
        """Apply an API-created compactor task directly to ConversationStore."""
        from engine.compact import record_compact_failure
        act = (task.result or {}).get('action')
        summary = _summary_text(task, task.input) if act == 'finish' else ''
        if summary:
            cr = commit_compact_locked(self, target_session_id, task.input, summary)
        elif _compact_overflow(task):
            cr = {'skipped': True, 'error': 'compact_input_overflow'}
        else:
            record_compact_failure(target_session_id)
            cr = {'error': 'compactor returned an empty or rejected summary' if act == 'finish'
                  else f'unexpected compactor action: {act or "empty"}'}

        success = not cr.get('error')
        self.eventlog.append(
            session_id=target_session_id, component='supervisor',
            type_='compact_done' if success else 'compact_skipped' if cr.get('skipped') else 'compact_failed',
            payload={'task_id': task.task_id, 'node_id': task.node_id, 'success': success, **cr},
        )
        self._resume_coalesced_compact_waiters_locked(
            task.task_id, target_session_id, compact_result=cr, success=success,
        )

    def _apply_compact_result_locked(self, task: Task) -> None:
        """compactor 完成后，对父 task 的上下文执行压缩并恢复父 task。

        Step 2（2026-04-16）：支持两条路径。
        - ConversationStore 路径：caller 是主节点（flag 开启）或子节点（有 child_session_id），
          直接操作 data/conversations/{target}.jsonl，用 summary 消息替换中间部分。
        - 旧 snapshot 路径：flag 关闭时的主节点，沿用 caller.input.context_ref 读写。
        """
        from engine.compact import apply_compact_summary
        from engine.context_store import load_context_snapshot, write_context_snapshot

        caller_id = task.caller_task_id
        caller = self.tasks.get(caller_id) if caller_id else None
        standalone_target_session_id = str(task.input.get("_compact_apply_to_session_id") or "").strip()
        if not caller and standalone_target_session_id:
            self._apply_standalone_compact_result_locked(task, standalone_target_session_id)
            return
        if not caller or caller.status != TaskStatus.suspended:
            # Primary caller may have been cancelled while a coalesced waiter is still suspended
            caller = next(
                (
                    t for t in self.tasks.values()
                    if t.status == TaskStatus.suspended
                    and t.input.get("_compact_dispatch_pending")
                    and t.waiting_for_task_id == task.task_id
                ),
                None,
            )
            if caller is None:
                return
            caller.input.pop("_compact_coalesced", None)

        act = str((task.result or {}).get("action") or "").strip()
        parent_ctx_ref = str(
            caller.result.get("context_ref")
            or caller.input.get("context_ref")
            or ""
        ).strip()

        # ---- 选择压缩路径 ----
        # 1. caller 提供 _compact_target_session_id / parent_session_id → ConversationStore（父 session）
        # 2. caller 无 parent 但 main_session_enabled → ConversationStore（当前 session）
        # 3. 否则 → 旧 snapshot 路径
        from clonoth_runtime import load_runtime_config
        _rc = load_runtime_config(self.workspace_root)
        _main_conv_enabled = bool(
            _rc.get("engine", {}).get("child_session", {}).get("main_session_enabled", True)
        )
        # [AutoC 2026-05-13] Why: child_session_id and branch session ids are
        # temporary copies, so compacting them does not shrink the parent history.
        # How: prefer the explicit target saved during dispatch, then the caller's
        # parent_session_id, and only then the caller session. Purpose: supervisor
        # result application matches engine-side parent-first target selection.
        target_sid_for_conv = str(
            caller.input.get("_compact_target_session_id")
            or caller.input.get("target_session_id")
            or caller.input.get("parent_session_id")
            or ""
        ).strip()
        if not target_sid_for_conv and _main_conv_enabled:
            # Step 2 修复：main_session_enabled=true 时无条件走 ConvStore 路径。
            # 原条件 `and not parent_ctx_ref` 会被 _persist_ctx 写入的 context_ref 拦住，
            # 导致 compact 走旧 snapshot 路径，而 runner.py 已改为从 JSONL 读取——读写不一致。
            target_sid_for_conv = caller.session_id

        try:
            _caller_compress_count = int(caller.input.get("_compact_compress_count", 0) or 0)
        except (TypeError, ValueError):
            _caller_compress_count = 0
        _caller_boundary_id = str(caller.input.get("_compact_boundary_id") or "")
        _caller_boundary_fp = str(caller.input.get("_compact_boundary_fp") or "")
        _caller_range_digest = str(caller.input.get("_compact_range_digest") or "")

        if _compact_overflow(task):
            cr = {'skipped': True, 'error': 'compact_input_overflow'}
            self._resume_compact_parent_locked(caller, parent_ctx_ref, compact_result=cr, success=False)
            self._resume_coalesced_compact_waiters_locked(task.task_id, target_sid_for_conv, compact_result=cr, success=False)
            return

        if act == 'finish':
            plan = task.input if task.input.get('_compact_dispatch') else caller.input
            summary = _summary_text(task, plan)

            if not summary:
                # Why: a failed/empty/rejected summary must not overwrite history
                # with a fixed placeholder (that deleted old summaries and messages
                # the model never summarized). How: fall through to the single
                # failure exit below, which records the breaker once and resumes
                # the parent as unsuccessful. Purpose: retry loop is broken by the
                # breaker without fabricating history.
                log.warning(
                    "compact: rejected summary for session %s; leaving history untouched",
                    target_sid_for_conv or caller.session_id,
                )

            if summary and target_sid_for_conv:
                cr = commit_compact_locked(self, target_sid_for_conv, plan, summary, caller)
                success = not cr.get('error')
                self._resume_compact_parent_locked(caller, parent_ctx_ref, compact_result=cr, success=success)
                self._resume_coalesced_compact_waiters_locked(
                    task.task_id, target_sid_for_conv, compact_result=cr, success=success,
                )
                return

            if summary and parent_ctx_ref:
                # ---- 旧 snapshot 路径（flag 关闭时的主节点）----
                snapshot = load_context_snapshot(self.workspace_root, parent_ctx_ref)
                if snapshot and isinstance(snapshot.get("messages"), list):
                    old_messages = snapshot["messages"]
                    keep_recent = int(caller.input.get("_compact_keep_recent", 6))
                    compressed = apply_compact_summary(
                        old_messages, summary, keep_recent=keep_recent,
                        threshold_tokens=int(caller.input.get("_compact_threshold_tokens", 0) or 256000),
                        compress_count=_caller_compress_count,
                        boundary_id=_caller_boundary_id,
                        boundary_fp=_caller_boundary_fp,
                        range_digest=_caller_range_digest,
                    )
                    if len(compressed) < len(old_messages):
                        snapshot["messages"] = compressed
                        write_context_snapshot(
                            self.workspace_root, parent_ctx_ref, snapshot,
                        )
                        self._resume_compact_parent_locked(
                            caller, parent_ctx_ref,
                            before=len(old_messages),
                            after=len(compressed),
                            success=True,
                        )
                        return

        # 失败路径：记录错误、发通知、恢复父 task
        _fail_sid = target_sid_for_conv or caller.session_id
        _fail_act = act or "unknown"
        _fail_detail = "摘要为空或被拒绝" if act == "finish" else f"压缩节点返回 {_fail_act}"
        _report_compact_failure(self, _fail_sid, _fail_detail)
        self._resume_compact_parent_locked(
            caller, parent_ctx_ref, success=False,
        )
        self._resume_coalesced_compact_waiters_locked(
            task.task_id, _fail_sid, success=False,
        )

    def _apply_compact_via_conv_store_locked(
        self, target_session_id: str, summary: str, *, keep_recent: int,
        threshold_tokens: int = 256000,
        compress_count: int = 0,
        has_active_branch: bool = False,
        caller_branch_task: Task | None = None,
        boundary_id: str = "",
        boundary_fp: str = "",
        range_digest: str = "",
        compact_input: dict | None = None,
    ) -> dict[str, Any]:
        """Step 2（2026-04-16）：在 ConversationStore 层面执行压缩。

        读取 target session 的 JSONL，用 summary 消息替换被摘要的旧消息范围。
        有锚点（boundary_id/boundary_fp）时严格只替换到“最后一条被摘要消息”，
        锚点后的未处理段、并发新增、分支尾段全部保留；没有锚点的旧调用沿用
        keep_recent/compress_count 按完整 task segment 替换以保持兼容。

        [2026-12-24] host system 行（role == "system"，任务终结通知/错误/取消等）不是压缩对象：
        它们不进摘要、不进 span 索引空间、不参与锚点/digest 校验，原样保留在原位；
        base_count 等游标仍按 raw 行数推进。所有改写都走模块级 `_compact_*` helper。

        compact_input: 规划器 dispatch dict（可选，旧调用不传）。识别的键：
          _compact_mode（"full" 默认 | "snip" | "stage"）、_compact_spans、
          _compact_preserve_users、_compact_prefix_count；锚点三件套在显式参数
          为空时也从此处回退读取。契约见 tests/test_compact_range_sync.py。

        Returns: dict with keys: before, after, total_segments, kept_segments, compressed_segments
        """
        from engine.conversation_store import ConversationStore, MessageType
        from engine.compact import (
            compact_range_digest,
            compute_effective_keep_recent,
            invalidate_stale_usage,
            is_snipped_message,
            locate_compact_anchor_index,
            split_task_segments,
        )

        store = ConversationStore(self.workspace_root / "data" / "conversations")

        # [2026-12-24] 规划器 dispatch dict（可选）。_compact_mode 里的 "full" 走默认
        # 锚点路径（可带 preserve_users），"snip"/"stage" 走 span 改写。
        _cmp = compact_input if isinstance(compact_input, dict) else {}
        _mode = str(_cmp.get("_compact_mode") or "").strip().lower()
        if _mode not in ("snip", "stage"):
            _mode = ""
        _preserve_users = bool(_cmp.get("_compact_preserve_users"))
        _spans_raw = _cmp.get("_compact_spans")
        try:
            _prefix_count = max(int(_cmp.get("_compact_prefix_count") or 0), 0)
        except (TypeError, ValueError):
            _prefix_count = 0
        _boundary_id = str(boundary_id or _cmp.get("_compact_boundary_id") or "")
        _boundary_fp = str(boundary_fp or _cmp.get("_compact_boundary_fp") or "")
        _range_digest = str(range_digest or _cmp.get("_compact_range_digest") or "")

        _parent_msgs = list(store.load(target_session_id))
        # 若触发压缩的是活跃入口分支，且该分支尾部已经累积了多个完整的对话段（如多轮 preempt 追问），
        # 先把分支尾部已完成的旧段（除最后一个当前活跃段外）并入父会话待压缩消息列表，
        # 并在确认压缩生效（after < before）落盘时同步推进分支 base_count，
        # 使父会话能够连同这些已完成段一并压缩，防止长程分支因内容滞留在 branch_tail 而无法压缩。
        # [2026-12-24] 规划前缀伸进了分支尾段（部分当前任务）时改用精确 pre-flush：
        # 只并到“凑满 _compact_prefix_count 条非 system 行”的那个 raw 行为止。
        _flushed: list[Any] = []
        _b_base = 0
        if caller_branch_task is not None and isinstance(getattr(caller_branch_task, "input", None), dict):
            _b_sid = str(caller_branch_task.input.get("branch_session_id") or "").strip()
            _p_sid = str(caller_branch_task.input.get("parent_session_id") or "").strip()
            if _b_sid and _p_sid == target_session_id:
                try:
                    _b_base = max(0, int(caller_branch_task.input.get("base_count") or 0))
                    _b_msgs = list(store.load(_b_sid))
                    if _prefix_count > 0:
                        _flushed = _compact_branch_tail_for_prefix(
                            _b_msgs, _b_base, _parent_msgs, _prefix_count,
                        )
                    elif _mode and _spans_raw is not None:
                        # span 改写是精确的：没有 prefix_count 就不搬分支尾段。
                        _flushed = []
                    elif len(_b_msgs) > _b_base:
                        _b_tail = _b_msgs[_b_base:]
                        _, _tail_segs = split_task_segments(_b_tail)
                        if len(_tail_segs) > 1:
                            last = _tail_segs[-2][-1]
                            _flushed = _b_tail[:next(i for i, row in enumerate(_b_tail) if row is last) + 1]
                except Exception as _flush_err:
                    log.warning("compact branch pre-flush failed for %s: %s", _b_sid, _flush_err)

        msgs = list(_parent_msgs)
        if _flushed:
            msgs.extend(_flushed)
        before = len(msgs)

        prefix_msgs, segments = split_task_segments(msgs)
        snipped_in_prefix = sum(1 for m in prefix_msgs if is_snipped_message(m))
        # 压缩视图：system 行不参与 span 索引、摘要与锚点/digest 校验。
        ns_msgs = _compact_non_system(msgs)

        try:
            _compress_count = max(int(compress_count or 0), 0)
        except (TypeError, ValueError):
            _compress_count = 0
        has_anchor = bool(_boundary_id or _boundary_fp)

        def _refuse(error: str) -> dict[str, Any]:
            log.warning(
                "conv_store compact: %s for %s; refusing write-back",
                error, target_session_id,
            )
            return {
                "before": before, "after": before,
                "total_segments": len(segments), "kept_segments": len(segments),
                "compressed_segments": 0,
                "error": error,
            }

        plan: dict[str, Any] | None = None
        removed: list[Any] = []
        if _mode:
            # L2 snip / L3 stage：span 列表定义精确替换，未选中的 gap 原样保留。
            plan, _plan_err = _compact_plan_from_spans(
                _spans_raw, _mode, summary, ns_msgs,
                boundary_id=_boundary_id, boundary_fp=_boundary_fp,
                range_digest=_range_digest,
            )
            if plan is None:
                return _refuse(_plan_err or "spans_invalid")
        elif has_anchor:
            # Why: only replace the exact range that was sent to the summarizer.
            # How: locate the last summarized message and validate the whole
            # range digest recorded at dispatch time. Purpose: concurrent new
            # summaries, appended messages and kept segments stay untouched.
            anchor_idx = locate_compact_anchor_index(
                msgs,
                boundary_id=_boundary_id,
                boundary_fp=_boundary_fp,
                range_digest=_range_digest,
            )
            if anchor_idx is None:
                return _refuse("anchor_missing_or_range_changed")
            removed = list(msgs[: anchor_idx + 1])
        else:
            # Legacy/no-anchor path: keep the historical segment policy so older
            # callers and tests stay compatible, but never shrink kept segments
            # after summarization (that dropped content the model never saw).
            min_keep = 0 if has_active_branch else 1
            if _compress_count > 0:
                if len(segments) < _compress_count:
                    log.warning(
                        "conv_store compact: compress_count=%d exceeds %d stored segments for %s; refusing",
                        _compress_count, len(segments), target_session_id,
                    )
                    return _refuse("segment_count_changed")
                keep_recent = max(min_keep, len(segments) - _compress_count)
            else:
                keep_recent = compute_effective_keep_recent(
                    segments,
                    keep_recent=max(keep_recent, 1),
                    threshold_tokens=threshold_tokens,
                    prefix_msgs=prefix_msgs,
                )
                if len(segments) <= keep_recent and snipped_in_prefix == 0:
                    if has_active_branch and len(segments) >= 1:
                        keep_recent = max(min_keep, len(segments) - 1)
                    elif len(segments) > 1:
                        keep_recent = len(segments) - 1
            if len(segments) <= keep_recent and snipped_in_prefix == 0:
                return {"before": before, "after": before, "total_segments": len(segments), "kept_segments": len(segments), "compressed_segments": 0}

            to_remove_segments = segments[:-keep_recent] if keep_recent > 0 else list(segments)
            removed_obj_ids = {id(m) for m in prefix_msgs}
            for seg in to_remove_segments:
                removed_obj_ids.update(id(m) for m in seg)
            removed = [m for m in msgs if id(m) in removed_obj_ids]
            # 只校验压缩视图（非 system 行）：通知插入不该让写回失败。
            if _range_digest and compact_range_digest(_compact_non_system(removed)) != _range_digest:
                return _refuse("range_changed")

        if plan is None:
            # 默认 full-summary 模式：被替换范围 -> 一段结构化摘要（可附带保留的真实用户输入）。
            # P6.5 Metadata Preservation: 被压缩掉的消息所属 task id（含继承来的
            # compressed_task_ids）写进摘要 meta，L2 才能据此判断哪些 task 已压过。
            plan, _plan_err = _compact_plan_from_removed(
                removed, ns_msgs, summary, _preserve_users,
            )
            if plan is None:
                return _refuse(_plan_err or "range_empty")

        if _prefix_count and plan['prefix_end'] != _prefix_count:
            return _refuse('range_changed')
        new_messages = _compact_apply_plan(msgs, plan)
        _original_ids = {id(m) for m in msgs}
        kept = [m for m in new_messages if id(m) in _original_ids]
        after = len(new_messages)
        _, kept_segments_after = split_task_segments(new_messages)
        result = {
            "before": before, "after": after,
            "total_segments": len(segments),
            "kept_segments": len(kept_segments_after),
            "compressed_segments": max(0, len(segments) - len(kept_segments_after)),
        }
        if after >= before:
            # [2026-05-17] Why: callers treat after==before as an unsuccessful
            # compact, so persisting a same-length replacement can mutate durable
            # history while the engine still believes compact failed. How: return
            # counts without replace_all unless the new message list is shorter.
            # Purpose: avoid no-op rewrites and prevent compact retry loops.
            return result

        invalidate_stale_usage(kept)
        store.replace_all(target_session_id, new_messages)
        # [2026-11-02] 审计修复：分支游标必须在父会话写盘成功之后才能推进。
        # Why: 旧实现先改 caller_branch_task.input[base_count]，replace_all 抛错时
        # 分支游标已前进，下一次 merge 会把尚未写入父会话的分支尾段当已合并丢掉。
        # How: 只把 base_count/base_last_id 推进放到 replace_all 成功之后。Purpose:
        # 写盘失败时父/子历史与游标三者都不变，重试不会丢消息。
        if _flushed and caller_branch_task is not None and isinstance(getattr(caller_branch_task, "input", None), dict):
            caller_branch_task.input.setdefault("orig_base_last_id", str(caller_branch_task.input.get("base_last_id") or ""))
            caller_branch_task.input["base_count"] = _b_base + len(_flushed)
            caller_branch_task.input["base_last_id"] = str(getattr(_flushed[-1], "id", "") or "")
        # A successful rewrite invalidates live usage for the parent and its branches.
        usage = getattr(self, '_session_context_usage', {})
        for sid in list(usage):
            if sid == target_session_id or self._route_session_id_for_session_locked(sid) == target_session_id:
                usage.pop(sid, None)
        # [AutoC 2026-05-13] Why: active branches forked before parent compact
        # keep their own old prefix and would otherwise resume or merge from an
        # uncompressed copy. How: after the parent rewrite succeeds, mirror a
        # simplified prefix compaction into active branch sessions. Purpose:
        # branch histories stay bounded while preserving branch-local tails.
        # 同一个 plan 原样套到入口分支和子会话上：它们自己的通知和尾段都保留。
        summary_msg = next(
            (m for m in new_messages
             if getattr(m, "message_type", "") == MessageType.SUMMARY
             and getattr(m, "source_task_id", "") == "compact_summary"),
            None,
        )
        self._sync_compact_to_branches(
            target_session_id,
            summary_msg,
            kept,
            boundary_id=_boundary_id,
            boundary_fp=_boundary_fp,
            range_digest=_range_digest,
            has_anchor=has_anchor,
            plan=plan,
        )
        return result

    def _clone_compact_summary_message(self, summary_msg: Any) -> Any:
        """Clone a compact summary message for a branch session."""
        # [AutoC 2026-05-13] Why: parent and branch JSONL files should not share
        # the same Message id even when they carry the same summary content. How:
        # create a new Message with copied content and metadata. Purpose: future
        # message-id based matching can distinguish parent and branch records.
        from uuid import uuid4
        from datetime import datetime, timezone
        from engine.conversation_store import Message, MessageType

        return Message(
            id=str(uuid4()),
            role=getattr(summary_msg, "role", "user") or "user",
            content=str(getattr(summary_msg, "content", "") or ""),
            message_type=getattr(summary_msg, "message_type", "") or MessageType.SUMMARY,
            created_at=datetime.now(timezone.utc).isoformat(),
            meta=dict(getattr(summary_msg, "meta", {}) or {}),
            source_node_id=getattr(summary_msg, "source_node_id", "") or "",
            source_task_id=getattr(summary_msg, "source_task_id", "") or "compact_summary",
        )

    def _sync_compact_to_branches(
        self, target_session_id: str, summary_msg: Any, to_keep: list[Any],
        boundary_id: str = "",
        boundary_fp: str = "",
        range_digest: str = "",
        has_anchor: bool = False,
        plan: dict[str, Any] | None = None,
    ) -> None:
        """Synchronize a successful parent compact into active branch sessions."""
        # [AutoC 2026-05-13] Why: already-forked branch sessions keep the old
        # uncompressed parent prefix after the parent JSONL is compacted. How:
        # find active entry branches for the parent and compact only their forked
        # prefix, while separately compacting ordinary active child sessions under
        # the same parent. Purpose: keep branch stores small without dropping
        # branch-local messages that still need to merge back.
        from engine.conversation_store import ConversationStore

        target = str(target_session_id or "").strip()
        if not target:
            return
        keep_recent = len(to_keep)
        store = ConversationStore(self.workspace_root / "data" / "conversations")

        entry_branches: dict[str, dict[str, Any]] = {}
        child_sessions: set[str] = set()
        for task in list(self.tasks.values()):
            if self._task_terminal(task):
                continue
            parent_sid = str(task.input.get("parent_session_id") or "").strip()
            branch_sid = str(task.input.get("branch_session_id") or "").strip()
            if parent_sid == target and branch_sid:
                info = entry_branches.setdefault(branch_sid, {"tasks": [], "base_count": 0})
                info["tasks"].append(task)
                try:
                    base_count = int(task.input.get("base_count") or 0)
                except Exception:
                    base_count = 0
                if base_count > int(info.get("base_count") or 0):
                    info["base_count"] = base_count

            child_sid = str(task.input.get("child_session_id") or "").strip()
            if task.session_id == target and child_sid:
                child_sessions.add(child_sid)

        for branch_sid, info in entry_branches.items():
            self._sync_entry_branch_compact_locked(
                store,
                branch_sid,
                summary_msg,
                keep_recent=keep_recent,
                base_count=int(info.get("base_count") or 0),
                tasks=list(info.get("tasks") or []),
                to_keep=to_keep,
                boundary_id=boundary_id,
                boundary_fp=boundary_fp,
                range_digest=range_digest,
                has_anchor=has_anchor,
                plan=plan,
            )

        for child_sid in child_sessions:
            self._sync_child_session_compact_locked(
                store,
                child_sid,
                summary_msg,
                keep_recent=keep_recent,
                boundary_id=boundary_id,
                boundary_fp=boundary_fp,
                range_digest=range_digest,
                has_anchor=has_anchor,
                plan=plan,
            )

    def _sync_entry_branch_compact_locked(
        self,
        store: Any,
        branch_session_id: str,
        summary_msg: Any,
        *,
        keep_recent: int,
        base_count: int,
        tasks: list[Task],
        to_keep: list[Any] | None = None,
        boundary_id: str = "",
        boundary_fp: str = "",
        range_digest: str = "",
        has_anchor: bool = False,
        plan: dict[str, Any] | None = None,
    ) -> None:
        """Compact the forked parent prefix of one active entry branch."""
        # [AutoC 2026-05-13] Why: entry branch merge uses base_count to append only
        # branch-local tail messages back to the parent. How: replace only the
        # forked prefix with summary + recent prefix messages, then update base_count
        # on active tasks. Purpose: branch sync cannot lose or duplicate the branch
        # tail during final merge.
        from engine.compact import invalidate_stale_usage, locate_compact_anchor_index
        branch = str(branch_session_id or "").strip()
        if not branch or base_count < 0:
            return
        try:
            branch_msgs = list(store.load(branch))
            if len(branch_msgs) < base_count:
                log.warning(
                    "compact branch sync skipped for %s: base_count=%d exceeds len=%d",
                    branch,
                    base_count,
                    len(branch_msgs),
                )
                return
            if has_anchor:
                # Protect concurrent branch history: only sync when the exact
                # summarized boundary exists inside the forked prefix being
                # replaced. Otherwise skip (branch keeps its own uncompressed
                # copy) instead of guessing and dropping branch-local rows.
                anchor_idx = locate_compact_anchor_index(
                    branch_msgs,
                    boundary_id=boundary_id,
                    boundary_fp=boundary_fp,
                    range_digest=range_digest,
                )
                if anchor_idx is None or anchor_idx >= base_count:
                    log.warning(
                        "compact branch sync skipped for %s: boundary anchor missing or outside replaced prefix",
                        branch,
                    )
                    return
            branch_prefix = branch_msgs[:base_count]
            branch_tail = branch_msgs[base_count:]
            if plan is not None:
                # [2026-12-24] 同一个 plan 原样套在这个 session 自己的行上：
                # 只有被摘要的前缀被改写，分支自己的通知和尾段原样保留。
                if int(plan.get("prefix_end") or 0) > len(_compact_non_system(branch_prefix)):
                    log.warning(
                        "compact branch sync skipped for %s: summarized range extends past the flushed base",
                        branch,
                    )
                    return
                if not _compact_plan_matches(plan, branch_msgs):
                    log.warning(
                        "compact branch sync skipped for %s: summarized range changed since parent compact",
                        branch,
                    )
                    return
                # base_count already includes the flushed raw rows. Previous
                # summaries have different IDs in each session, so matching by
                # parent ID would move them into the tail on a second pass.
                new_base = _compact_apply_plan(branch_prefix, plan)
                invalidate_stale_usage(new_base)
            else:
                if to_keep is not None:
                    prefix_keep = list(to_keep)
                else:
                    prefix_keep = branch_prefix[-keep_recent:] if keep_recent > 0 else []
                invalidate_stale_usage(prefix_keep)
                new_base = [self._clone_compact_summary_message(summary_msg)] + prefix_keep
            invalidate_stale_usage(branch_tail)
            store.replace_all(branch, new_base + branch_tail)
            base_last_id = str(getattr(new_base[-1], "id", "") or "") if new_base else ""
            for task in tasks:
                task.input.setdefault("orig_base_last_id", str(task.input.get("base_last_id") or ""))
                task.input["base_count"] = len(new_base)
                task.input["base_last_id"] = base_last_id
                task.updated_at = _now()
            log.info(
                "compact branch sync: %s base %d → %d, preserved tail=%d",
                branch,
                base_count,
                len(new_base),
                len(branch_tail),
            )
        except Exception as exc:
            log.warning("compact branch sync failed for %s: %s", branch, exc)

    def _sync_child_session_compact_locked(
        self,
        store: Any,
        child_session_id: str,
        summary_msg: Any,
        *,
        keep_recent: int,
        boundary_id: str = "",
        boundary_fp: str = "",
        range_digest: str = "",
        has_anchor: bool = False,
        plan: dict[str, Any] | None = None,
    ) -> None:
        """Apply simplified compact sync to one active ordinary child session."""
        # [AutoC 2026-05-13] Why: ordinary child sessions are not merged by
        # base_count, so they can use the same simple summary + recent messages
        # shape as the parent. How: replace the whole child JSONL when doing so
        # shortens it. Purpose: long-lived active child sessions do not keep an
        # outdated uncompressed parent fork.
        from engine.compact import invalidate_stale_usage, locate_compact_anchor_index
        child = str(child_session_id or "").strip()
        if not child:
            return
        try:
            child_msgs = list(store.load(child))
            before = len(child_msgs)
            if plan is not None:
                # [2026-12-24] 同一个 plan 原样套到子会话：子会话自己的通知和尾段都保留。
                if has_anchor:
                    anchor_idx = locate_compact_anchor_index(
                        child_msgs,
                        boundary_id=boundary_id,
                        boundary_fp=boundary_fp,
                        range_digest=range_digest,
                    )
                    if anchor_idx is None:
                        log.warning(
                            "compact child sync skipped for %s: boundary anchor missing or range changed",
                            child,
                        )
                        return
                if not _compact_plan_matches(plan, child_msgs):
                    log.warning(
                        "compact child sync skipped for %s: summarized range changed since parent compact",
                        child,
                    )
                    return
                new_child = _compact_apply_plan(child_msgs, plan)
                if len(new_child) >= before:
                    return
                _child_ids = {id(m) for m in child_msgs}
                invalidate_stale_usage([m for m in new_child if id(m) in _child_ids])
                store.replace_all(child, new_child)
                log.info(
                    "compact child sync: %s %d → %d (plan)",
                    child,
                    before,
                    len(new_child),
                )
                return
            if has_anchor:
                # Anchored sync replaces only the summarized prefix through the
                # recorded boundary; any child-local or concurrent tail is kept.
                anchor_idx = locate_compact_anchor_index(
                    child_msgs,
                    boundary_id=boundary_id,
                    boundary_fp=boundary_fp,
                    range_digest=range_digest,
                )
                if anchor_idx is None:
                    log.warning(
                        "compact child sync skipped for %s: boundary anchor missing or range changed",
                        child,
                    )
                    return
                child_keep = child_msgs[anchor_idx + 1:]
                if before <= 1 + len(child_keep):
                    return
                invalidate_stale_usage(child_keep)
                store.replace_all(child, [self._clone_compact_summary_message(summary_msg)] + child_keep)
                log.info(
                    "compact child sync: %s %d → %d (anchored)",
                    child,
                    before,
                    1 + len(child_keep),
                )
                return
            if before <= keep_recent + 1:
                return
            child_keep = child_msgs[-keep_recent:] if keep_recent > 0 else []
            invalidate_stale_usage(child_keep)
            store.replace_all(child, [self._clone_compact_summary_message(summary_msg)] + child_keep)
            log.info(
                "compact child sync: %s %d → %d",
                child,
                before,
                1 + len(child_keep),
            )
        except Exception as exc:
            log.warning("compact child sync failed for %s: %s", child, exc)

    def _resume_compact_parent_locked(
        self, caller: Task, context_ref: str, *,
        compact_result: dict[str, Any] | None = None,
        before: int = 0, after: int = 0, success: bool = True,
        deduped: bool = False,
    ) -> None:
        """恢复等待压缩的父 task。"""
        caller.status = TaskStatus.pending
        caller.waiting_for_task_id = None
        caller.worker_id = None
        caller.lease_expires_at = None
        caller.updated_at = _now()
        if compact_result:
            _rd = {"type": "compact_done", "success": success, **compact_result}
        else:
            _rd = {"type": "compact_done", "success": success, "before": before, "after": after}
        if deduped:
            _rd["deduped"] = True
        caller.input["resume_data"] = _rd
        caller.input["context_ref"] = context_ref
        caller.input.pop("_compact_dispatch_pending", None)
        caller.input.pop("_compact_coalesced", None)
        self._event_task_snapshot("task_resumed", caller)

    def _resume_coalesced_compact_waiters_locked(
        self,
        compactor_task_id: str,
        target_session_id: str,
        *,
        compact_result: dict[str, Any] | None = None,
        before: int = 0,
        after: int = 0,
        success: bool = True,
    ) -> None:
        """Resume any secondary tasks that coalesced onto the same compaction."""
        target = str(target_session_id or "").strip()
        for waiter in list(self.tasks.values()):
            if waiter.status != TaskStatus.suspended or not waiter.input.get("_compact_dispatch_pending"):
                continue
            same_compactor = bool(compactor_task_id and waiter.waiting_for_task_id == compactor_task_id)
            same_target = bool(target and str(waiter.input.get("_compact_target_session_id") or "").strip() == target)
            if not (same_compactor or same_target):
                continue
            w_ctx_ref = str(
                waiter.result.get("context_ref")
                or waiter.input.get("context_ref")
                or ""
            ).strip()
            is_coalesced = bool(waiter.input.get("_compact_coalesced", True))
            self._resume_compact_parent_locked(
                waiter,
                w_ctx_ref,
                compact_result=compact_result,
                before=before,
                after=after,
                success=success,
                deduped=is_coalesced,
            )


    # ------------------------------------------------------------------ #
    #  Turn Summary — 非阻塞轮摘要节点化
    #  原先在 engine/runner.py 中做阻塞式 LLM 调用生成轮摘要，
    #  改为 supervisor 在 task 完成后按需触发独立的 system.turn_summarizer 节点。
    #  Created: 2026-04-25
    # ------------------------------------------------------------------ #

    def _is_turn_summary_result(self, task: Task) -> bool:
        """判断是否是 turn_summarizer 子 task 的完成事件。"""
        return bool(task.input.get("_turn_summary_dispatch"))

    def _apply_turn_summary_result_locked(self, task: Task) -> None:
        """summarizer 完成后，将摘要回写到 TaskRecord。

        write_task_record 是 append 模式（追加到 JSONL），所以回写 summary 时
        会追加一条新记录。同一 task_id 出现多次时，后者覆盖前者——
        snip_history 遍历全部 records 取最后一条有 summary 的。
        """
        act = str((task.result or {}).get("action") or "").strip()
        _ts_route_sid = str(task.input.get("_target_session_id") or task.session_id or "").strip()
        if act != "finish":
            log.warning(
                "turn_summary: summarizer returned action=%s for task %s",
                act or "empty", str(task.task_id or "")[:12],
            )
            if _ts_route_sid:
                self.eventlog.append(
                    session_id=_ts_route_sid,
                    component="supervisor",
                    type_="system_notice",
                    payload={
                        "level": "warning",
                        "title": "轮摘要生成失败",
                        "text": f"摘要节点返回 {act or 'empty'}，不影响正常对话。",
                        "subsystem": "turn_summary",
                    },
                )
            return

        result = (task.result or {}).get("result") or {}
        summary = str(result.get("text") or "").strip()
        if not summary or len(summary) < 50:
            log.warning(
                "turn_summary: output too short (%d chars) for task %s",
                len(summary), str(task.input.get("_target_task_id") or "")[:12],
            )
            return

        target_task_id = str(task.input.get("_target_task_id") or "").strip()
        target_session_id = str(task.input.get("_target_session_id") or "").strip()
        if not target_task_id or not target_session_id:
            log.warning("turn_summary: missing target_task_id or target_session_id")
            return

        # 回写 TaskRecord：追加一条 updated record
        try:
            from engine.task_record import TaskRecord, write_task_record, load_task_records
            from pathlib import Path
            records = load_task_records(Path(self.workspace_root), target_session_id)
            for r in reversed(records):
                if r.task_id == target_task_id:
                    r.summary = summary
                    write_task_record(Path(self.workspace_root), r)
                    log.info("Turn summary written for task %s: %d chars", target_task_id[:12], len(summary))
                    break
        except Exception as e:
            log.warning("Failed to write turn summary for task %s: %s", target_task_id[:12], e)

    def _maybe_trigger_turn_summary_locked(self, task: Task) -> None:
        """Task 完成后，检查是否需要创建轮摘要后置任务。

        门控条件：
        - 仅对 finish/fail 的 node 类型 task 触发
        - 不对系统内部任务触发（避免递归）
        - tool_call_count >= 3 或 total_tokens >= 4000
        - runtime.yaml 中 engine.turn_summary.enabled 为 true
        """
        act = str((task.result or {}).get("action") or "").strip()
        if act not in ("finish", "fail") or task.kind != TaskKind.node:
            return
        # 不对系统内部任务触发
        if task.input.get("_system_task"):
            return
        # [AutoC 2026-05-30] Why: persistent 子节点（accumulate 模式）需要轮摘要来支持 snip compact。
        # How: 仅跳过 fresh/fork 模式的一次性子节点，保留 accumulate 模式的。
        # Purpose: scout/smith 等持久节点能正常触发轮摘要和压缩。
        if task.caller_task_id:
            _child_ctx_mode = str(task.input.get("context_mode") or "").strip()
            if _child_ctx_mode in ("fresh", "fork") or not _child_ctx_mode:
                return

        runtime_cfg = load_runtime_config(self.workspace_root)
        if not get_bool(runtime_cfg, "engine.turn_summary.enabled", True):
            return

        # 门控：仅针对长工具链，短任务不触发
        min_calls = get_int(runtime_cfg, "engine.turn_summary.min_tool_calls", 3)
        _tool_call_count = (task.result or {}).get("_tool_call_count", 0)
        if _tool_call_count < min_calls:
            return

        # 格式化 task 消息，作为 summarizer 的输入
        _instruction = ""
        # [Fork/Merge 2026-05-12] 入口分支完成后，摘要任务必须回到主 session。
        # 原因：branch JSONL 已经在 finalize 中 merge 并 cleanup，继续读取 task.session_id
        # 会访问已删除的分支。做法：无 child_session_id 时读取 route_session_id。
        # 目的：轮摘要仍能基于合并后的主 ConversationStore 生成。
        _route_sid = self._route_session_id_for_task_locked(task)
        try:
            from pathlib import Path
            from engine.conversation_store import ConversationStore
            _store = ConversationStore(Path(self.workspace_root) / "data" / "conversations")
            _child_sid = task.input.get("child_session_id") or ""
            _load_sid = _child_sid if _child_sid else _route_sid
            _all_msgs = _store.load(_load_sid)
            _task_msgs = [m for m in _all_msgs if m.source_task_id == task.task_id]
            if not _task_msgs:
                return
            _instruction = _format_task_messages_for_turn_summary(_task_msgs)
        except Exception as e:
            log.warning("Failed to format task messages for turn summary: %s", e)
            return

        if not _instruction.strip():
            return

        summarizer_node = get_str(runtime_cfg, "engine.turn_summary.node_id", "system.turn_summarizer").strip()

        # [2026-05-07] Give turn_summarizer its own child session so its messages
        # don't pollute the parent conversation JSONL.
        # Why: previously used task.session_id directly, causing all summarizer
        # tool_call/tool_result messages to be written into the parent's JSONL,
        # creating orphan tool pairs that Anthropic/Gemini reject with 400.
        _sum_child_sid, _ = self.get_or_create_child_session(
            _route_sid, summarizer_node, "turn_summary", "fresh",
        )
        _summary_generation = self._current_session_generation_locked(_route_sid) or task.session_generation

        self._create_task_locked(
            session_id=_route_sid,
            session_generation=_summary_generation,
            kind=TaskKind.node,
            node_id=summarizer_node,
            input_data={
                "instruction": _instruction,
                "_system_task": True,
                "_turn_summary_dispatch": True,
                "_target_task_id": task.task_id,
                # [AutoC 2026-05-30] Why: persistent 子节点的 TaskRecord 存在 child_session_id 下，
                # 轮摘要回写时需要从正确的 transcript JSONL 找到记录。
                # How: 优先使用 child_session_id。 Purpose: snip compact 能找到摘要。
                "_target_session_id": str(task.input.get("child_session_id") or "").strip() or _route_sid,
                "child_session_id": _sum_child_sid,
            },
            continuation={},
            source_inbound_seq=None,
            caller_task_id=None,
        )
