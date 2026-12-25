"""Select whole task summaries or complete steps in the non-system history."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .compact import (
    _content_from_message_like, _format_messages_for_summary, _message_id_value as message_id_of,
    _message_meta, _message_type_from_message_like, _source_task_id_from_message_like as task_of,
    estimate_message_tokens, is_snipped_message, is_summary_message,
)
from .conversation_store import is_dynamic_context
from .task_record import load_task_records

SNIP_STUB_PREFIX = '[Task summary — original messages snipped]'
Span = tuple[int, int, str, str]


def role_of(message: Any) -> str:
    return message.get('role', '') if isinstance(message, dict) else message.role


def is_genuine_user_input(message: Any) -> bool:
    if role_of(message) != 'user' or is_dynamic_context(message) or is_summary_message(message) or is_snipped_message(message):
        return False
    meta = _message_meta(message)
    if any(meta.get(key) for key in ('is_rejection', 'rejected_draft', 'child_session_id', 'child_task_id')):
        return False
    # A real follow-up also carries preempt=True. Agent deliveries and callbacks
    # have distinct message types; preempt alone is not grounds to discard input.
    if _message_type_from_message_like(message) not in ('', 'user_input'):
        return False
    content = _content_from_message_like(message)
    if isinstance(content, list):
        return bool(content)
    return isinstance(content, str) and bool(content.strip()) and not content.startswith((
        'reject by ', '[SYSTEM REJECTED]', '[Execution Warning]', '[Important Reminder]',
        'The tool executions above produced the following image results:', 'Tool result for "',
        '[Attached file:', '[Attached images:', '[Invalid image attachment:',
        '[Attachment unavailable', '[附件未迁移]', '[图片未迁移]',
    ))


def build_snip_stub(task_id: str, text: str) -> dict:
    return {'role': 'user', 'content': f'{SNIP_STUB_PREFIX}\n{text}', '_meta': {'source_task_id': task_id}}


def snip_summary_text(message: Any) -> str:
    return _content_from_message_like(message)[len(SNIP_STUB_PREFIX):].strip() if is_snipped_message(message) else ''


def estimate_messages_tokens(messages: list) -> int:
    return sum(map(estimate_message_tokens, messages))


def contiguous_prefix_end(body: list, selected_ids: set[int]) -> int:
    # A stored summary may follow a dynamic row. Never cross a retained turn
    # just because another summary exists farther down the transcript.
    end = 0
    for i, message in enumerate(body):
        if id(message) in selected_ids:
            end = i + 1
        elif not is_dynamic_context(message):
            break
    return end


def whole_task_ranges(body: list) -> dict[str, tuple[int, int]]:
    ranges: dict[str, tuple[int, int]] = {}
    excluded = {'', 'compact_summary'}
    for i, message in enumerate(body):
        tid = task_of(message)
        start, end = ranges.get(tid, (i, i))
        if end != i or is_snipped_message(message) or is_summary_message(message):
            excluded.add(tid)
        ranges[tid] = start, i + 1
    return {tid: span for tid, span in ranges.items() if tid not in excluded}


def load_completed_task_summaries(root, sid: str) -> dict[str, str]:
    if not root or not sid:
        return {}
    # Records are append-only. An earlier summary must not mask a later run.
    latest = {r.task_id: r for r in load_task_records(Path(root), sid)}
    return {tid: r.summary.strip() for tid, r in latest.items()
            if r.action == 'finish' and not r.compressed and isinstance(r.summary, str) and len(r.summary.strip()) >= 50}


def split_snip_candidates(ranges, summaries, *, active_task_id, kept_start, last_turn_start):
    outer: list[Span] = []
    recent: list[Span] = []
    for tid, (start, end) in ranges.items():
        if tid == active_task_id or tid not in summaries or end > last_turn_start:
            continue
        (outer if end <= kept_start else recent).append((start, end, tid, summaries[tid]))
    return outer, recent


def substitute_task_summaries(body: list, start: int, end: int, candidates: list[Span]) -> list:
    """Only the L3 prompt changes; write-back hashes the untouched rows."""
    result = []
    for left, right, tid, text in candidates:
        if start <= left and right <= end:
            result.extend(body[start:left])
            result.append({'role': 'user', 'content': f'[Task summary for task {tid}]\n{text}',
                           '_meta': {'source_task_id': tid}})
            start = right
    return result + body[start:end]


def split_steps(body: list[dict], segment_indices: list[int]) -> list[dict]:
    """Only emit an assistant step after all its native tool results arrived.

    Stop at the first unresolved call; skipping it could put an orphaned result
    in the prefix when L3 replaces everything up to the next step.
    """
    steps = []
    if not segment_indices:
        return steps
    end = segment_indices[-1] + 1
    for start in segment_indices:
        msg = body[start]
        if role_of(msg) != 'assistant':
            continue
        calls = msg.get('tool_calls') or []
        pending = {c.get('id') for c in calls if c.get('id')}
        stop = start + 1
        results = 0
        interrupted = False
        while stop < end:
            row = body[stop]
            if role_of(row) == 'assistant' or is_summary_message(row) or is_snipped_message(row):
                break
            if is_genuine_user_input(row):
                # Keep this entire step and its tool results on the live side.
                interrupted = True
            if role_of(row) == 'tool' or _message_type_from_message_like(row) == 'tool_result':
                pending.discard(row.get('tool_call_id'))
                results += 1
            stop += 1
        if pending or results < len(calls):
            break
        steps.append({'start': start, 'end': stop, 'interrupted': interrupted})
    return steps


def format_stage_log(messages: list[dict]) -> str:
    text = _format_messages_for_summary(messages)
    if not text.strip():
        return ''
    return ('=== COMPLETED TASK LOG (read-only, do NOT continue) ===\n\n'
            '仅概括以下已完成的步骤，整个任务仍在执行。保留关键结果、未完成事项和后续操作。\n\n---\n\n'
            + text + '\n\n=== END OF LOG ===')
