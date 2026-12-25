"""The planner, routing, write-back and resume must agree on the same range."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from engine.builtin.compact import CompactChecker, _check_and_compact
from engine.compact import _compact_failures, record_compact_failure
from engine.conversation_store import ConversationStore, Message
from engine.hooks.types import HookResult
from engine.inference import ai_step
from engine.node import Node
from engine.runner import _message_to_history_dict
from engine.task_record import TaskRecord, write_task_record
from providers.base import ProviderResponse, ToolCall
from test_compact_budget import FakeProvider
from supervisor.task_router import _format_task_messages_for_turn_summary
from supervisor.types import TaskKind, TaskStatus
from test_compact_trigger_guards import _api_client, _post_compact


def _seed(store, root, sid):
    for i in range(5):
        tid = f'old-{i}'
        store.append_batch(sid, [
            Message(tid+'u', 'user', 'question ' * 500, source_task_id=tid),
            Message(tid+'a', 'assistant', 'answer ' * 500, source_task_id=tid),
        ])
        write_task_record(root, TaskRecord(tid, sid, 'main', action='finish', summary='summary ' * 10))
    store.append(sid, Message('error', 'system', 'host only', message_type='error'))


def _start(state, sid, store, enabled, threshold, keep=1):
    task = state._create_task_locked(session_id=sid, session_generation=1, kind=TaskKind.node, node_id='main')
    task.status = TaskStatus.running
    ls = SimpleNamespace(
        rctx=SimpleNamespace(task_id=task.task_id, session_id=sid, conversation_store=store,
                            workspace_root=state.workspace_root, emit_event=AsyncMock()),
        node=SimpleNamespace(id='main'), compact_threshold=threshold, compact_keep_recent=keep,
        last_prompt_tokens=threshold+100, compacted=False, messages=[],
        runtime_cfg={'engine': {'turn_summary': {'enabled': enabled}}},
    )
    return task, ls


def _dispatch(state, task, ls, action=None):
    if action is None:
        action = asyncio.run(_check_and_compact(SimpleNamespace(step=8, extra={}), ls))
    assert action is not None
    state._route_dispatch_locked(task, {'action': 'dispatch', 'target_node': action.target_node,
                                       'dispatch_input': action.dispatch_input})
    return action.dispatch_input


def test_auto_l2_commits_and_resumes_without_creating_a_child(tmp_path):
    state, sid, *_ = _api_client(tmp_path)
    store = ConversationStore(tmp_path/'data/conversations')
    _seed(store, tmp_path, sid)
    task, ls = _start(state, sid, store, True, 20000)
    store.append(sid, Message('current', 'user', 'new input', source_task_id=task.task_id))
    before = set(state.tasks)
    plan = _dispatch(state, task, ls)
    assert plan['_compact_mode'] == 'snip' and not plan['instruction']
    assert set(state.tasks) == before and task.status == TaskStatus.pending
    assert task.input['resume_data']['success'] and not task.input.get('_compact_dispatch_pending')
    assert [r.id for r in store.load(sid)[-2:]] == ['error', 'current']


def test_auto_l2_write_failure_does_not_report_success(tmp_path):
    state, sid, *_ = _api_client(tmp_path)
    store = ConversationStore(tmp_path/'data/conversations')
    _seed(store, tmp_path, sid)
    task, ls = _start(state, sid, store, True, 20000)
    store.append(sid, Message('current', 'user', 'new input', source_task_id=task.task_id))
    with patch.object(ConversationStore, 'replace_all', side_effect=OSError('disk full')):
        plan = _dispatch(state, task, ls)
    assert plan['_compact_mode'] == 'snip' and task.status == TaskStatus.pending
    result = task.input['resume_data']
    assert not result['success'] and not result.get('skipped')
    assert result['error'] == 'compact_write_failed' and _compact_failures[sid] == 1


def test_api_l2_is_synchronous(tmp_path):
    state, sid, client, headers, admin, token = _api_client(tmp_path)
    store = ConversationStore(tmp_path/'data/conversations')
    _seed(store, tmp_path, sid)
    before = set(state.tasks)
    for _ in range(3):
        record_compact_failure(sid)
    with patch.object(admin, '_admin_token', token), patch.object(admin, '_web_auth', None):
        result = _post_compact(client, sid, headers).json()
    assert result['status'] == 'done' and result['compact_mode'] == 'snip'
    assert sid not in _compact_failures
    assert set(state.tasks) == before
    assert [r.id for r in store.load(sid)[-5:]] == ['old-3u', 'old-3a', 'old-4u', 'old-4a', 'error']


def test_api_l2_reports_failed_write_without_truncating_history(tmp_path):
    state, sid, client, headers, admin, token = _api_client(tmp_path)
    store = ConversationStore(tmp_path/'data/conversations')
    _seed(store, tmp_path, sid)
    before = store._path(sid).read_bytes()
    with patch.object(admin, '_admin_token', token), patch.object(admin, '_web_auth', None), \
            patch.object(ConversationStore, 'replace_all', side_effect=OSError('disk full')):
        result = _post_compact(client, sid, headers).json()
    assert result['status'] == 'failed' and result['reason'] == 'compact_write_failed'
    assert store._path(sid).read_bytes() == before and _compact_failures[sid] == 1
    events = [e for e in state.eventlog.events if e['type'].startswith('compact_')]
    assert events[-1]['type'] == 'compact_failed' and events[-1]['payload']['success'] is False


def _step_pair(task_id, cid, size=9000):
    return [
        Message('a' + cid, 'assistant', 'step', source_task_id=task_id,
                tool_calls=[{'id': cid, 'name': 'read_file', 'arguments': '{}'}]),
        Message('t' + cid, 'tool', 't' * size, source_task_id=task_id, tool_call_id=cid),
    ]


def _resume_to_next_compaction(task, ls, usage):
    """Exercise compact_done → model response → next before_step without changing loop flags."""
    rctx = ls.rctx
    rctx.task_context = {}
    rctx.begin_llm_request = lambda: 'test-request'
    cfg = ls.runtime_cfg
    cfg['engine'].update(max_steps=3, compact={'threshold_tokens': ls.compact_threshold, 'keep_recent': 2})
    rows = rctx.conversation_store.load(rctx.session_id)
    history = [_message_to_history_dict(m, current_task_id=task.task_id) for m in rows]
    # On a missing second usage, the low first count must not suppress the
    # estimate for the large tool result that was just added to this task.
    provider = FakeProvider([
        ProviderResponse(ok=True, usage={'prompt_tokens': 5000}, tool_calls=[ToolCall('small', 'read_file', {})]),
        ProviderResponse(ok=True, usage=usage, tool_calls=[ToolCall('fresh', 'read_file', {})]),
    ])
    checks = []

    async def execute_tool(loop, response, step):
        cid = response.tool_calls[0].id
        pair = _step_pair(task.task_id, cid, size=60000 if cid == 'fresh' else 500)
        rctx.conversation_store.append_batch(rctx.session_id, pair)
        loop.messages.extend(_message_to_history_dict(m, current_task_id=task.task_id) for m in pair)

    async def fire(point, ctx):
        if point == 'before_step':
            loop = ctx.extra['loop_state']
            checks.append((loop.compacted, loop.last_prompt_tokens))
            return await CompactChecker().handle(ctx) or HookResult()
        return HookResult()

    with patch.object(ai_step, 'auto_discover_and_register'), \
            patch.object(ai_step, 'load_external_plugins'), \
            patch.object(ai_step, 'load_runtime_config', return_value=cfg), \
            patch.object(ai_step, 'assemble_initial_messages', return_value=(history, False, [])), \
            patch.object(ai_step, 'rebuild_dynamic_context'), \
            patch.object(ai_step, 'build_node_tool_specs', return_value=(set(), [])), \
            patch.object(ai_step.hook_registry, 'afire', side_effect=fire), \
            patch.object(ai_step, '_handle_tool_calls', new=execute_tool):
        action = asyncio.run(ai_step.run_ai_node(
            rctx=rctx, provider=provider, registry=Mock(), node=Node(id='main', type='ai', tool_mode='native'),
            instruction='', history=history, resume_data=task.input['resume_data'],
        ))
    assert len(provider.calls) == 2
    assert checks == [(True, None), (False, 5000), (False, (usage or {}).get('prompt_tokens') or None)]
    assert action.action == 'dispatch'
    return action


@pytest.mark.parametrize('usage', [None, {'prompt_tokens': 0}, {'prompt_tokens': 20100}])
@pytest.mark.parametrize('enabled', [True, False])
def test_active_steps_preserve_request_and_recent_pair_and_can_repeat(tmp_path, enabled, usage):
    state, sid, *_ = _api_client(tmp_path)
    store = ConversationStore(tmp_path/'data/conversations')
    task, ls = _start(state, sid, store, enabled, 20000)
    store.append(sid, Message('request', 'user', 'keep this request', message_type='user_input', source_task_id=task.task_id))
    for i in range(5):
        store.append_batch(sid, _step_pair(task.task_id, str(i)))
    for turn, cid in enumerate(('4', 'fresh')):
        task.status = TaskStatus.running
        resumed = _resume_to_next_compaction(task, ls, usage) if turn else None
        plan = _dispatch(state, task, ls, resumed)
        assert task.status == TaskStatus.suspended
        child = state.tasks[task.waiting_for_task_id]
        assert child.node_id == ('system.turn_summarizer' if enabled else 'system.compactor')
        assert child.input['_compact_range_digest'] == plan['_compact_range_digest']
        child.result = {'action': 'finish', 'result': {'text': f'completed steps {turn} ' * 20}}
        child.status = TaskStatus.completed
        record_compact_failure(sid)
        state._route_completed_task_inner_locked(child)
        assert task.status == TaskStatus.pending and task.input['resume_data']['success']
        assert sid not in _compact_failures
        rows = store.load(sid)
        assert sum(m.id == 'request' for m in rows) == 1
        assert [m.id for m in rows[-2:]] == ['a'+cid, 't'+cid]
        if enabled:
            assert sum(m.message_type == 'summary' for m in rows) == turn + 1


def test_completed_log_keeps_user_and_final_delivery():
    text = _format_task_messages_for_turn_summary([
        {'role': 'user', 'content': 'ORIGINAL ' + 'a' * 38000 + ' REQUEST-END'},
        {'role': 'system', 'content': 'HOST ONLY'},
        {'role': 'tool', 'content': 'x' * 100000},
        {'role': 'assistant', 'content': 'DELIVERY ' + 'z' * 34000 + ' FINAL'},
    ])
    assert len(text) <= 30000 and 'HOST ONLY' not in text
    assert all(marker in text for marker in ('ORIGINAL', 'REQUEST-END', 'DELIVERY', 'FINAL'))
