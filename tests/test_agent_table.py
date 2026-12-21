"""End-to-end Table scheduling with real Supervisor claims, history and receipts, no LLM."""
import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from engine.builtin import agent_table
from engine.builtin.agent_table.routes import make_router
from engine.builtin.agent_table.service import TableService
from engine.conversation_store import ConversationStore, Message
from engine.hooks.loader import register_declared_nodes, register_meta_handler
from supervisor import admin_api
from supervisor.eventlog import EventLog
from supervisor.state import SupervisorState


@pytest.fixture
def case(tmp_path):
    nodes = tmp_path / 'config/nodes'
    nodes.mkdir(parents=True)
    (nodes / 'main.yaml').write_text('id: main\ntype: ai\noutput_mode: hybrid\ntool_access: all\n')
    with patch('supervisor.state.auto_discover_and_register', return_value={}), \
            patch('engine.hooks.loader.load_external_plugins', return_value=0):
        state = SupervisorState(workspace_root=tmp_path, policy=SimpleNamespace(),
                                eventlog=EventLog(tmp_path / 'data/events.jsonl', run_id='tables'))
    state._default_entry_node = lambda: 'main'
    state._maybe_trigger_turn_summary_locked = lambda task: None
    with state.hook_registry.collecting('agent_table'):
        register_declared_nodes('agent_table', agent_table.PLUGIN_META, state._supervisor_ctx, agent_table)
    rt = state.execution_runtime
    sid = state.get_or_create_session(channel='web', conversation_key='web:publisher')
    rt.submit_input(sid, 'research', 'first')
    c = SimpleNamespace(state=state, rt=rt, service=TableService(rt, tmp_path, background=False),
                        history=ConversationStore(tmp_path / 'data/conversations'))
    c.owner = claim(c)
    yield c
    c.service.close()
    state.hook_registry.unload_plugin('agent_table')


def claim(c):
    task = c.state.assign_next_task(worker_id='test')
    assert task
    tid, execution = task['task_id'], task['execution_id']
    ids = task['input'].get('delivery_ids', [])
    if ids:
        msg = Message(id=tid, role='user', content=task['input']['instruction'], source_task_id=tid,
                      meta={'delivery_ids': ids}, message_type=task['input']['inbound_message_type'])
        c.history.append(task['session_id'], msg)
        c.rt.admit(tid, ids, tid, execution)
    return c.rt.task_info(tid, 'test', c.state.tasks[tid].session_generation, execution)


def finish(c, actor, text):
    c.state.complete_task(task_id=actor['task_id'], worker_id='test', execution_id=actor['execution_id'],
                          result={'action': 'finish', 'result': {'text': text}})
    c.service.tick()


def spawn(c, owner, count=2, key='spawn'):
    data = c.service.operate(owner, 'spawn_table', {'count': count, 'objective': 'inspect'}, key)
    c.service.tick()
    return c.service.tables[data['id']]


@pytest.mark.parametrize(('args', 'expected'), [
    ({}, ['A', 'B', 'C']),
    ({'members': []}, ['A', 'B', 'C']),
    ({'members': [], 'count': 2}, ['A', 'B']),
    ({'members': [{'name': 'X', 'node': None}], 'count': 3}, ['X']),
])
def test_spawn_member_precedence(case, args, expected):
    data = case.service.operate(case.owner, 'spawn_table', {'objective': 'inspect', **args}, 'spawn')
    table = case.service.tables[data['id']]
    assert [m['name'] for m in table['members']] == expected


@pytest.mark.parametrize('args', [
    {'members': False}, {'members': {}}, {'members': ''},
    {'members': [], 'count': 0}, {'members': [], 'count': True}, {'count': 9},
    {'members': [{'name': str(i)} for i in range(9)], 'count': 1},
])
def test_spawn_rejects_invalid_member_options(case, args):
    with pytest.raises(ValueError):
        case.service.operate(case.owner, 'spawn_table', {'objective': 'inspect', **args}, 'spawn')
    assert not case.service.tables


def test_all_keys_present_through_table_api(case, monkeypatch):
    monkeypatch.setattr(admin_api, '_admin_token', 'local-table-test')
    monkeypatch.setattr(admin_api, '_web_auth', None)
    app = FastAPI()
    app.include_router(make_router(case.rt, case.service))
    fields = {t['name']: t['input_schema']['properties'] for t in agent_table.PLUGIN_META['tools']}
    with TestClient(app, headers={'Authorization': 'Bearer local-table-test'}) as client:
        def send(actor, call_id, tool, **args):
            auth = {k: actor[k] for k in ('task_id', 'generation', 'execution_id')}
            auth.update(worker_id='test', tool_call_id=call_id)
            body = {key: args.get(key) for key in fields[tool]}
            response = client.post('/tools/' + tool, params=auth, json=body)
            assert response.status_code == 200, response.text
            return response.json()

        send(case.owner, 'spawn', 'spawn_table', objective='inspect', count=3, members=[])
        assert len(send(case.owner, 'list', 'manage_table', action='list')['tables']) == 1
        case.service.tick()
        a = claim(case)
        assert send(a, 'read', 'table_read')['members'] == ['A', 'B', 'C']
        row = send(a, 'post', 'table_post', text='hello', mentions=['B'])
        assert row['reply_to'] is None
        assert send(a, 'pin', 'table_post', pin=row['id'])['pins'] == [row['id']]
        assert send(a, 'unpin', 'table_post', unpin=row['id'])['pins'] == []
        send(a, 'create', 'table_todo', action='create', title='review', note='keep')
        assert send(a, 'claim', 'table_todo', action='claim', id=1)['items'][0]['note'] == 'keep'
        send(a, 'write', 'table_result', text='report', revision=0)
        assert send(a, 'read-back', 'table_result') == {'text': 'report', 'revision': 1, 'unread': 0}
        assert 'token_budget' not in fields['spawn_table'] and 'token_budget' not in fields['manage_table']
        assert 'mentions' in fields['manage_table']


def test_usage_after_response_only(case, monkeypatch):
    assert agent_table.PLUGIN_META['hook_points'] == [('after_llm_call', 'account')]
    monkeypatch.setattr(admin_api, '_admin_token', 'usage-test')
    monkeypatch.setattr(admin_api, '_web_auth', None)
    app = FastAPI()
    app.include_router(make_router(case.rt, case.service), prefix='/v1/plugins/agent_table')
    op = case.service.operate
    tid = op(case.owner, 'spawn_table', {'objective': 'x', 'count': 1}, 'x')['id']
    case.service.tick()
    task = case.state.assign_next_task(worker_id='engine')
    assert task['input']['task_context']['member_session']
    plugin = agent_table.AgentTablePlugin()
    manage = {'table_id': tid, 'action': 'status'}

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://offline',
                                     headers={'Authorization': 'Bearer usage-test'}) as http:
            run = SimpleNamespace(http=http, supervisor_url='http://offline', worker_id='engine',
                                  task_id=task['task_id'], execution_id=task['execution_id'],
                                  session_generation=task['session_generation'], task_context=task['input']['task_context'],
                                  current_llm_request_id='request1')
            usage = dict(prompt_tokens=90, cached_prompt_tokens=20, completion_tokens=10)
            ctx = SimpleNamespace(rctx=run, node=SimpleNamespace(id='agent_table.member'),
                                  messages=[], response=SimpleNamespace(usage=usage))
            for _ in range(2):
                assert await plugin.account(ctx) is None
            run.current_llm_request_id = 'request2'
            ctx.response.usage = {'prompt_tokens': 3_000_000}
            assert await plugin.account(ctx) is None
            assert not ctx.messages and case.service.tables[tid]['status'] == 'active'
            assert not case.state.is_task_preempted(case.owner['task_id'])['preempted']
            # A rejected report cannot stop inference or update the totals.
            run.execution_id = 'stale'
            run.current_llm_request_id = 'request3'
            assert await plugin.account(ctx) is None

    asyncio.run(scenario())
    status = op(case.owner, 'manage_table', manage, 'status')
    assert 'budget' not in status
    assert status['usage'] == status['member_usage']['A'] == dict(
        calls=2, charged=3_000_080, prompt_tokens=3_000_090, completion_tokens=10,
        cached_prompt_tokens=20, uncached_prompt_tokens=3_000_070)
    assert status['first_request_usage']['calls'] == 1
    assert status['first_request_usage']['charged'] == 80


def test_usage_tree_isolation_and_persistence(case):
    c = case
    parent = spawn(c, c.owner, 1)
    a = claim(c)
    child = spawn(c, a, 1, 'second')
    other = spawn(c, c.owner, 1, 'third')
    sid = child['members'][0]['session_id']
    report = {'request_id': 'abc', 'usage': {'prompt_tokens': 7, 'cached_prompt_tokens': 3}}
    c.service.record_usage(sid, 'task1', report)
    assert parent['usage']['charged'] == 4 and 'usage' not in other
    assert 'token_budget' not in parent
    # Simulate an installation with the previous file layout and a paused tree.
    for t in (parent, child):
        t['budget_root'] = t.pop('usage_root')
        if t is parent:
            t.update(token_budget=3, status='paused', error='token budget exhausted')
        c.service.store.save(t)
    c.service.close()
    c.service = TableService(c.rt, c.state.workspace_root, background=False)
    assert c.service.tables[parent['id']]['status'] == 'paused'
    c.service.operate(c.owner, 'manage_table', {'table_id': parent['id'], 'action': 'resume'}, 'resume')
    c.service.record_usage(sid, 'task1', report)
    c.service.record_usage(sid, 'task1', {'request_id': 'xyz', 'usage': {'completion_tokens': 3}})
    c.service.record_usage(sid, 'task2', {'request_id': 't', 'usage': {'prompt_tokens': 3_000_000}})
    status = c.service.operate(c.owner, 'manage_table', {'table_id': parent['id'], 'action': 'status'}, 'status')
    assert status['status'] == 'active' and status['usage']['charged'] == 3_000_007
    assert status['first_request_usage']['charged'] == 3_000_004
    assert status['member_usage'][child['id'] + ':A']['calls'] == 3


def test_unread_and_explicit_mentions_during_discussion(case):
    c = case
    t = spawn(c, c.owner, count=3)
    a = claim(c)
    op = c.service.operate
    message = {'action': 'message', 'table_id': t['id']}
    op(c.owner, 'manage_table', {**message, 'text': 'FYI @C'}, 'p1')
    assert op(a, 'table_post', {'text': 'my post'}, 'a1')['unread'] == 1
    c.service.tick()
    assert not c.state.is_task_preempted(a['task_id'])['preempted']
    assert not c.state.assign_next_task(worker_id='test')
    assert op(a, 'table_todo', {}, 'list')['unread'] == 1
    assert op(a, 'table_result', {}, 'result')['unread'] == 1
    # A directed message must not wait for the speaker to finish.
    directed = {**message, 'text': 'please check', 'mentions': ['C', 'C']}
    for _ in range(2):
        op(c.owner, 'manage_table', directed, 'p2')
        c.service.tick()
    target = claim(c)
    assert target['session_id'] == t['members'][2]['session_id']
    assert not c.state.assign_next_task(worker_id='test')
    assert t['turn'] == a['task_id'] and t['inputs'] == 2
    assert op(target, 'table_todo', {}, 'inbox')['unread'] == 2
    assert op(a, 'table_read', {'limit': 1}, 'page')['unread'] == 1
    assert op(a, 'table_read', {}, 'rest')['unread'] == 0
    assert op(a, 'table_read', {'after': 0, 'limit': 1}, 'old')['unread'] == 0
    finish(c, target, 'done')
    finish(c, a, 'already posted')
    assert claim(c)['session_id'] == t['members'][1]['session_id']


def test_paused_mentions_wait_for_resume_and_replay_once(case):
    c = case
    t = spawn(c, c.owner)
    speaker = claim(c)
    op = c.service.operate
    args = {'table_id': t['id']}
    op(c.owner, 'manage_table', {**args, 'action': 'pause'}, 'pause')
    message = {'text': 'look here', 'mentions': ['B']}
    op(speaker, 'table_post', message, 'direct')
    c.service.tick()
    assert t['inputs'] == 1
    op(c.owner, 'manage_table', {**args, 'action': 'resume'}, 'resume')
    c.service.tick()
    target = claim(c)
    assert target['session_id'] == t['members'][1]['session_id']
    op(speaker, 'table_post', message, 'direct')
    c.service.tick()
    assert t['inputs'] == 2 and not c.state.is_task_preempted(target['task_id'])['preempted']


def test_review_mention_precedes_submission(case):
    c = case
    t = spawn(c, c.owner)
    finish(c, claim(c), 'A')
    finish(c, claim(c), 'B')
    c.service.tick()
    a, b = claim(c), claim(c)
    op = c.service.operate
    op(a, 'table_result', {'text': 'report', 'revision': 0}, 'write')
    finish(c, a, '')
    finish(c, b, '')
    finish(c, claim(c), 'review A')
    last = claim(c)
    op(last, 'table_post', {'text': 'recheck', 'mentions': ['A']}, 'direct')
    c.service.tick()
    target = claim(c)
    assert target['session_id'] == t['members'][0]['session_id']
    finish(c, last, '')
    assert t['status'] == 'active'
    finish(c, target, '')
    assert t['status'] == 'completed'


def test_chat_review_routing_and_resubmission(case):
    c = case
    t = spawn(c, c.owner)
    a, b = t['members']
    assert not c.state.tasks[t['turn']].input['branch_session_id']
    first = claim(c)
    assert first['session_id'] == a['session_id'] and c.state.assign_next_task(worker_id='another') is None
    op = c.service.operate
    op(first, 'table_todo', {'action': 'create', 'title': 'compare'}, 'create')
    op(first, 'table_todo', {'action': 'claim', 'id': 1}, 'claim')
    finish(c, first, 'initial plan')
    second = claim(c)
    assert op(second, 'table_read', {}, 'read')['messages'][0]['text'] == 'initial plan'
    finish(c, second, 'agreed')
    c.service.tick()
    left, right = claim(c), claim(c)
    assert {left['session_id'], right['session_id']} == {a['session_id'], b['session_id']}
    assert not c.state.tasks[left['task_id']].input['branch_session_id']
    finish(c, right, 'internal only')
    op(left, 'table_post', {'text': 'ordinary post'}, 'post')
    c.service.tick()
    assert not c.state.assign_next_task(worker_id='test')
    op(left, 'table_post', {'text': 'check again', 'mentions': ['B']}, 'mention')
    c.service.tick()
    new_b = claim(c)
    assert new_b['session_id'] == b['session_id'] and new_b['task_id'] != right['task_id']
    assert 'check again' in c.history.load(b['session_id'])[-1].content
    op(new_b, 'table_post', {'text': 'checked', 'mentions': ['A']}, 'reply')
    c.service.tick()
    pre = c.state.is_task_preempted(left['task_id'])
    assert 'checked' in pre['message'] and not c.state.assign_next_task(worker_id='test')
    c.history.append(left['session_id'], Message(id='ack', role='user', content=pre['message'],
                     source_task_id=left['task_id'], meta={'delivery_ids': pre['delivery_ids']}))
    c.state.consume_preempt_message(left['task_id'], pre['message'], 0, delivery_ids=pre['delivery_ids'],
                                    message_id='ack', execution_id=left['execution_id'])
    op(left, 'table_todo', {'action': 'complete', 'id': 1}, 'done')
    op(left, 'table_result', {'revision': 0, 'text': 'checked report'}, 'doc')
    finish(c, new_b, 'resolved')
    finish(c, left, 'work done')
    assert t['phase'] == 'review'
    assert all(m['text'] != 'internal only' for m in c.service.store.messages(t))
    finish(c, claim(c), 'review one')
    finish(c, claim(c), 'review two')
    assert t['status'] == 'completed' and not any(e['type'] == 'outbound_message' for e in c.state.eventlog.events)
    c.service.tick()
    notification = c.state.is_task_preempted(c.owner['task_id'])
    assert 'checked report' in notification['message'] and len(notification['delivery_ids']) == 1


def test_reload_pause_cancel_and_scope(case):
    c = case
    t = spawn(c, c.owner)
    first = claim(c)
    args = {'table_id': t['id'], 'action': 'pause'}
    with pytest.raises(PermissionError):
        c.service.operate(first, 'manage_table', args, 'cannot')
    with pytest.raises(PermissionError):
        c.service.operate(c.owner, 'table_read', {}, 'cannot')
    c.service.operate(c.owner, 'manage_table', args, 'pause')
    finish(c, first, 'before reload')
    c.service.close()
    c.service = TableService(c.rt, c.state.workspace_root, background=False)
    c.service.tick()
    assert not c.state.assign_next_task(worker_id='test')
    args['action'] = 'resume'
    c.service.operate(c.owner, 'manage_table', args, 'resume')
    c.service.tick()
    second = claim(c)
    assert c.service.operate(second, 'table_read', {}, 'read')['messages'][0]['text'] == 'before reload'
    args['action'] = 'cancel'
    c.service.operate(c.owner, 'manage_table', args, 'cancel')
    assert c.state.is_task_cancelled(second['task_id'])
    assert not c.state.is_task_preempted(c.owner['task_id'])['preempted']


def test_recursive_result_goes_only_to_immediate_publisher(case):
    c = case
    parent = spawn(c, c.owner, 1)
    finish(c, claim(c), 'P')
    c.service.tick()
    publisher = claim(c)
    sub = spawn(c, publisher, 1, 'child')
    finish(c, publisher, 'waiting for sub')
    child = claim(c)
    assert not c.service.operate(child, 'table_read', {}, 'read')['messages']
    finish(c, child, 'Q')
    c.service.tick()
    worker = claim(c)
    c.service.operate(worker, 'table_result', {'revision': 0, 'text': 'child report'}, 'doc')
    finish(c, worker, 'done')
    finish(c, claim(c), 'checked')
    assert parent['phase'] == 'work' and sub['status'] == 'completed'
    next_actor = claim(c)
    assert next_actor['session_id'] == publisher['session_id']
    assert 'child report' in c.state.tasks[next_actor['task_id']].input['instruction']
    assert not c.state.is_task_preempted(c.owner['task_id'])['preempted']
    assert all(m['text'] != 'Q' for m in c.service.store.messages(parent))


def test_rework_and_idle_owner_delivery(case):
    c = case
    t = spawn(c, c.owner, 1)
    finish(c, c.owner, 'waiting')
    finish(c, claim(c), 'plan')
    c.service.tick()
    finish(c, claim(c), 'work')
    reviewer = claim(c)
    c.service.operate(reviewer, 'table_todo', {'action': 'create', 'title': 'missing test'}, 'todo')
    finish(c, reviewer, 'repeat')
    c.service.tick()
    assert t['round'] == 2 and t['phase'] == 'work'
    worker = claim(c)
    for action in ('claim', 'complete'):
        c.service.operate(worker, 'table_todo', {'action': action, 'id': 1}, action)
    c.service.operate(worker, 'table_result', {'text': 'verified', 'revision': 0}, 'report')
    finish(c, worker, 'fixed')
    finish(c, claim(c), 'now correct')
    owner = claim(c)
    assert t['status'] == 'completed' and owner['session_id'] == c.owner['session_id']
    assert 'verified' in c.state.tasks[owner['task_id']].input['instruction']
    assert not c.state.assign_next_task(worker_id='test')


def test_plugin_background_drives_all_phases_without_polling(case):
    c = case
    c.service.close()
    handler = register_meta_handler(c.state.hook_registry, agent_table, agent_table.PLUGIN_META,
                                    ledger_name='agent_table', context=c.state._supervisor_ctx)
    c.service = handler.service
    notified = threading.Event()
    unsubscribe = c.rt.subscribe(lambda e: notified.set() if e.get('receipt') else None)
    try:
        start = c.service.operate(c.owner, 'spawn_table', {'objective': 'measure', 'count': 1}, 'auto')
        for phase in ['discussion', 'work', 'review']:
            assert notified.wait(4), c.service.tables[start['id']]
            notified.clear()
            actor = claim(c)
            assert phase in c.state.tasks[actor['task_id']].input['instruction']
            if phase == 'work':
                c.service.operate(actor, 'table_result', {'text': 'evidence', 'revision': 0}, 'answer')
            c.state.complete_task(task_id=actor['task_id'], worker_id='test', execution_id=actor['execution_id'],
                                  result={'action': 'finish', 'result': {'text': phase}})
        assert notified.wait(4)
        assert 'evidence' in c.state.is_task_preempted(c.owner['task_id'])['message']
        assert c.service.tables[start['id']]['status'] == 'completed'
    finally:
        unsubscribe()


def test_cancelled_owner_does_not_restart_team(case):
    c = case
    t = spawn(c, c.owner)
    first = claim(c)
    c.state.cancel_session(c.owner['session_id'])
    c.service.tick()
    assert t['status'] == 'cancelled' and c.state.is_task_cancelled(first['task_id'])
    assert not c.state.assign_next_task(worker_id='test')


def test_one_member_cannot_delegate_unlisted_node(case):
    c = case
    t = spawn(c, c.owner)
    a = claim(c)
    with pytest.raises(PermissionError):
        c.service.operate(a, 'spawn_table', {'objective': 'x', 'members': [{'name': 'Y', 'node': 'main'}]}, 'bad')
    assert len(c.service.tables) == 1 and t['phase'] == 'discussion'


def test_supervisor_restart_between_speakers(case):
    c = case
    table = spawn(c, c.owner)
    first = claim(c)
    c.service.operate(c.owner, 'manage_table', {'action': 'pause', 'table_id': table['id']}, 'pause')
    finish(c, first, 'saved before restart')
    c.service.close()
    root = c.state.workspace_root
    with patch('supervisor.state.auto_discover_and_register', return_value={}), \
            patch('engine.hooks.loader.load_external_plugins', return_value=0):
        c.state = SupervisorState(workspace_root=root, policy=SimpleNamespace(),
                                  eventlog=EventLog(root / 'data/events.jsonl', run_id='after-restart'))
    c.rt = c.state.execution_runtime
    c.state._default_entry_node = lambda: 'main'
    c.service = TableService(c.rt, root, background=False)
    c.rt.submit_input(c.owner['session_id'], 'resume', 'after-restart')
    owner = claim(c)
    c.service.operate(owner, 'manage_table', {'action': 'resume', 'table_id': table['id']}, 'resume')
    c.service.tick()
    second = claim(c)
    assert second['session_id'] == table['members'][1]['session_id']
    assert [m['text'] for m in c.service.store.messages(table)] == ['saved before restart']
    c.service.tick()
    assert not c.state.assign_next_task(worker_id='test')


def test_member_read_pages_survive_retries_and_reload(case):
    c = case
    table = spawn(c, c.owner)
    first = claim(c)

    def read(actor, key, **args):
        page = c.service.operate(actor, 'table_read', args, key)
        return [row['id'] for row in page['messages']]

    assert read(first, 'empty') == []
    for i in range(3):
        c.service.operate(first, 'table_post', {'text': str(i)}, f'post-{i}')
    assert read(first, 'empty') == []
    assert read(first, 'start', limit=2) == [1, 2]
    assert read(first, 'next') == [3]
    assert read(first, 'back', after=0, limit=1) == [1]
    assert read(first, 'future', after=100) == []
    c.service.close()
    c.service = TableService(c.rt, c.state.workspace_root, background=False)
    c.service.operate(first, 'table_post', {'text': 'later'}, 'later')
    assert read(first, 'next') == [3]
    assert read(first, 'start', limit=2) == [1, 2]
    assert read(first, 'unread') == [4]
    assert read(first, 'caught-up') == []
    finish(c, first, 'not another post')
    second = claim(c)
    status = {'action': 'status', 'table_id': table['id']}
    assert len(c.service.operate(c.owner, 'manage_table', status, 'status')['messages']) == 4
    assert read(second, 'start') == [1, 2, 3, 4]
    assert read(second, 'next') == []


def test_finish_fallback_is_scoped_to_speaker_and_turn(case):
    c = case
    table = spawn(c, c.owner)
    a = claim(c)
    op = c.service.operate
    op(a, 'table_post', {'text': 'plan'}, 'a-plan')
    finish(c, a, 'repeat plan')
    b = claim(c)
    op(b, 'table_post', {'pin': 1}, 'pin')
    c.service.store.post(table, 'A', {'text': 'from A'}, 'other')
    finish(c, b, 'agreed')
    c.service.tick()
    left, right = claim(c), claim(c)
    op(left, 'table_post', {'text': 'work update'}, 'work')
    op(left, 'table_result', {'text': 'result', 'revision': 0}, 'report')
    finish(c, left, 'private')
    finish(c, right, 'also private')
    finish(c, claim(c), 'review A')
    reviewer = claim(c)
    op(reviewer, 'table_post', {'text': 'review B'}, 'review')
    finish(c, reviewer, 'repeat review')
    assert [m['text'] for m in c.service.store.messages(table)] == [
        'plan', 'from A', 'agreed', 'work update', 'review A', 'review B',
    ]
