import asyncio
import json
import sys
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from clonoth_sdk.client import ClonothClient
from supervisor.api import _send_ws_json
from supervisor.event_budget import MAX_EVENT_BYTES
from supervisor.task_store import TaskStoreMixin
from supervisor.types import Task


def _wire(kind, payload, **extra):
    event = {'seq': 42, 'session_id': 'branch', 'type': kind, 'payload': payload, **extra}
    before = deepcopy(event)
    frames = []

    async def send_text(text):
        frames.append(text)

    asyncio.run(_send_ws_json(SimpleNamespace(send_text=send_text), event))
    assert event == before  # HTTP catch-up, other subscribers and EventLog share this object.
    text, = frames
    row = json.loads(text)
    assert (row['type'], row['seq'], row['session_id']) == (kind, 42, 'branch')
    return row['payload'], len(text.encode('utf-8'))


def test_dream_audit_snapshot_does_not_change_execution_or_restart_input():
    now = datetime.now(timezone.utc)
    route = {'book/id': {'ns': 'owner', 'ws': '@work'}}
    task = Task(task_id='t', session_id='s', node_id='system.dream', kind='node',
                created_at=now, updated_at=now,
                input={'instruction': '🌙中文' * 120_000, '_memory_route': route,
                       'task_context': {'is_system_task': True, '_memory_route': route}},
                result={'action': 'dispatch', '_runtime_state': {'log': 'private'}, 'dispatch_input': route})
    before = task.model_dump(mode='json')
    audit = TaskStoreMixin()._event_payload_for_task(task)
    assert task.model_dump(mode='json') == before
    assert Task.model_validate(before).input == task.input
    assert '_memory_route' not in audit['input']
    assert audit['input']['task_context'] == {'is_system_task': True}
    assert audit['input']['instruction_truncated']
    assert audit['input']['instruction'].startswith('🌙中文')
    assert len(audit['input']['instruction'].encode()) <= 4096
    assert audit['result'] == {'action': 'dispatch', 'dispatch_input_omitted': True}
    assert len(json.dumps(audit, ensure_ascii=False).encode()) < MAX_EVENT_BYTES


def test_oversized_snapshot_and_legacy_ws_preserve_route_and_failure():
    now = datetime.now(timezone.utc)
    origin = {'parent_conversation_key': 'discord:1', 'parent_session_id': 'parent'}
    context = {'conversation_key': 'agent:child', 'is_system_task': False}
    task = Task(task_id='t', session_id='branch', created_at=now, updated_at=now, kind='node',
                source_inbound_seq=72, caller_task_id='caller', node_id='child',
                input={'task_context': context, '_dispatch_origin': origin, 'branch_session_id': 'branch',
                       'resume_data': {'huge': 'x' * 1_100_000}},
                result={'action': 'fail', 'error': 'bad', 'result': {'text': '文' * 24_000}})
    wire, size = _wire('task_completed', task.model_dump(mode='json'))
    assert size <= MAX_EVENT_BYTES
    for row in (wire, TaskStoreMixin()._event_payload_for_task(task)):
        assert row['truncated'] and row['task_id'] == 't' and row['source_inbound_seq'] == 72
        assert row['caller_task_id'] == 'caller' and row['node_id'] == 'child'
        assert row['input']['_dispatch_origin'] == origin
        assert row['input']['task_context'] == context
        assert row['input']['branch_session_id'] == 'branch'
        assert row['result'] == {'action': 'fail', 'error': 'bad'}


@pytest.mark.parametrize(('kind', 'fields'), [
    ('tool_call_end', {'result': '汉' * 23000}),  # <64K chars but >64 KiB
    ('tool_call_end', {'result': {'content': 'a' * 1000000}, 'raw_inline': '文' * 30000}),
    ('tool_call_start', {'arguments': {'text': '🌙' * 18000}}),
    ('tool_call_delta', {'delta': '\x01' * 40000}),
    ('tool_call_end', dict.fromkeys(('result', 'raw_inline', 'arguments'), '\x00' * 20000)),
])
def test_oversized_tool_events(kind, fields):
    wire, size = _wire(kind, {'task_id': 't', 'tool_call_id': 'call', 'status': 'success', **fields})
    assert size <= MAX_EVENT_BYTES and wire['truncated']
    assert (wire['task_id'], wire['tool_call_id'], wire['status']) == ('t', 'call', 'success')


def test_oversized_envelope_rechecked_and_small_tool_event_unmodified():
    payload = {'task_id': 't', 'result': {'ok': True, 'content': '中文'}}
    assert _wire('tool_call_end', payload)[0] == payload
    wire, size = _wire('tool_call_end', payload, extra='x' * 200000)
    assert size <= MAX_EVENT_BYTES and wire['task_id'] == 't' and wire['truncated']


@pytest.mark.parametrize('kind', ['inbound_message', 'outbound_message', 'intermediate_reply',
                                  'assistant_text', 'approval_requested', 'approval_decided', 'delivery'])
def test_non_preview_events_are_lossless(kind):
    payload = {'text': '文' * 30000, 'result': {'nested': 'z' * 90000}, 'delivery_ids': ['id']}
    wire, size = _wire(kind, payload)
    assert wire == payload and size > MAX_EVENT_BYTES


def test_sdk_ws_finite_receive_limit(monkeypatch):
    @asynccontextmanager
    async def connect(url, **kwargs):
        assert kwargs['max_size'] == 32 * 1024 * 1024
        assert kwargs['ping_interval'] is None
        yield Socket()

    class Socket:
        async def send(self, text):
            assert json.loads(text) == {'last_seq': 8}

        async def __aiter__(self):
            yield '{"seq":9}'

    async def run():
        client = ClonothClient('http://localhost')
        return [event async for event in client.ws_connect(8)]

    monkeypatch.setitem(sys.modules, 'websockets', SimpleNamespace(connect=connect))
    assert asyncio.run(run()) == [{'seq': 9}]
