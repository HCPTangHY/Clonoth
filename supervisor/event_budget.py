"""Bound diagnostic copies. Task execution, restart handoffs and message delivery are separate."""
from __future__ import annotations

import json
from typing import Any

MAX_EVENT_BYTES = 64 * 1024
_TASK_EVENTS = {
    'task_created', 'task_started', 'task_completed', 'task_cancelled', 'task_cancel_requested',
    'task_failed', 'task_requeued', 'task_suspended', 'task_resumed', 'task_interrupted', 'task_preempted',
}
_TOOL_EVENTS = {'tool_call_start', 'tool_call_delta', 'tool_call_end'}


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _preview(text: str) -> str:
    # Slice before encoding: a compactor instruction can be many MiB.
    limit = 4096
    prefix = text[:limit].encode('utf-8')
    if len(text) <= limit and len(prefix) <= limit:
        return text
    suffix = '... [truncated]'
    return prefix[:limit - len(suffix)].decode('utf-8', 'ignore') + suffix


def _fields(obj: Any, names: str) -> dict:
    """Keep only small scalar metadata; never turn a partial identifier into a route."""
    if not isinstance(obj, dict):
        return {}
    selected = {}
    for key in names.split():
        if key not in obj or isinstance(obj[key], (list, dict)):
            continue
        value = obj[key]
        limit = 2048 if key.endswith('conversation_key') else 512
        if len(str(value)) <= limit and len(_json(value).encode('utf-8')) <= limit:
            selected[key] = value
    return selected


def _task_metadata(payload: dict) -> dict:
    slim = _fields(payload, 'task_id session_id session_generation kind node_id tool_name status '
                   'caller_task_id source_inbound_seq worker_id execution_id waiting_for_task_id '
                   'cancel_requested cancel_reason created_at updated_at is_system_task')
    data = payload.get('input') or {}
    if isinstance(data, dict):
        short = _fields(data, 'parent_session_id branch_session_id child_session_id _system_task '
                        '_async_dispatch child_task_id child_node_id caller_node_id inbound_child_task_id '
                        'inbound_child_node_id inbound_caller_node_id context_mode dispatch_context_mode')
        # EventRouter needs these to associate a child with its original channel.
        for key in ('task_context', '_dispatch_origin', 'dispatch_origin'):
            if data.get(key):
                short[key] = _fields(data[key], 'conversation_key parent_conversation_key route_conversation_key '
                                     'parent_session_id branch_session_id caller_task_id caller_node_id '
                                     'is_system_task entry_node_id channel context_mode dispatch_context_mode')
        slim['input'] = short
    slim['result'] = _fields(payload.get('result'), 'action error dispatch_input_omitted')
    slim['truncated'] = True
    return slim


def task_snapshot(task: Any) -> dict:
    """EventLog is an audit view; RestartRecovery uses the full Task directly."""
    payload = task.model_dump(mode='json', exclude={
        'input': {'_memory_route': True, '_compact_spans': True, 'task_context': {'_memory_route'}},
        'result': {'dispatch_input', '_runtime_state'},
    })
    if 'dispatch_input' in task.result:
        payload['result']['dispatch_input_omitted'] = True
    data = payload['input']
    for key in ('instruction', 'active_tasks_summary'):
        value = data.get(key)
        if isinstance(value, str):
            data[key] = _preview(value)
            if data[key] != value:
                data[key + '_truncated'] = True
    # Nested resume data, attachments and batch results can independently be huge.
    if len(_json(payload).encode('utf-8')) > MAX_EVENT_BYTES - 4096:
        return _task_metadata(payload)
    return payload


def websocket_text(event: dict) -> str:
    """Create an independent WS view; subscribers and HTTP catch-up share the original row."""
    text = _json(event)
    kind = event.get('type')
    # Messages, approvals and deliveries are not disposable diagnostic previews.
    if kind not in _TASK_EVENTS and kind not in _TOOL_EVENTS:
        return text
    if len(text.encode('utf-8')) <= MAX_EVENT_BYTES:
        return text
    payload = event.get('payload')
    if not isinstance(payload, dict):
        payload = {}
    envelope = _fields(event, 'schema_version seq event_id ts run_id session_id component type')
    if kind in _TASK_EVENTS:
        slim = _task_metadata(payload)
    else:
        slim = _fields(payload, 'task_id node_id tool_call_id tool_name id name index item_id status event '
                       'elapsed_ms llm_request_id source_inbound_seq is_system_task parent_session_id '
                       'branch_session_id execution_id error format rejected rejection_code result_visibility')
        slim['truncated'] = True
        for key in ('result', 'raw_inline', 'arguments', 'delta', 'arguments_delta'):
            value = payload.get(key)
            if isinstance(value, str):
                slim[key] = _preview(value)
            elif isinstance(value, dict):
                slim[key] = {**_fields(value, 'ok success error path message'), 'truncated': True}
    text = _json({**envelope, 'payload': slim})
    if len(text.encode('utf-8')) > MAX_EVENT_BYTES:
        # JSON control escapes can expand previews sixfold; drop only those previews.
        for key in ('result', 'raw_inline', 'arguments', 'delta', 'arguments_delta'):
            slim.pop(key, None)
        text = _json({**envelope, 'payload': slim})
    if len(text.encode('utf-8')) > MAX_EVENT_BYTES:
        raise ValueError('WebSocket diagnostic metadata exceeded its byte budget')
    return text
