"""Exercise the real Web routes and task completion path; no model service is needed."""
import json

import pytest
from fastapi.testclient import TestClient

from engine.builtin.loader import load_single_builtin
from engine.conversation_store import ConversationStore, Message
from engine.node import load_node
from supervisor import admin_api
from supervisor.api import create_app
from supervisor.config_store import ConfigStore
from test_member_runtime import boot, env

BASE = '/v1/plugins/session_title'
NODE = 'system.session_title'


@pytest.fixture
def case(env, tmp_path, monkeypatch):
    runtime, state, sid = env
    monkeypatch.setattr(admin_api, '_admin_token', 'title-test')
    monkeypatch.setattr(admin_api, '_web_auth', None)
    load_single_builtin(state.hook_registry, 'session_title', context=state._supervisor_ctx)
    app = create_app(state=state, process_manager=None, config_store=ConfigStore(path=tmp_path / 'data/config.yaml'))
    with TestClient(app, headers={'Authorization': 'Bearer title-test'}) as client:
        yield state, sid, client
    state.hook_registry.unload_plugin('session_title')


def send(state, sid, text, **extra):
    info = state.sessions[sid]
    event = state.eventlog.append(session_id=sid, component='supervisor', type_='inbound_message',
                                  payload={'channel': info.channel, 'text': text, 'conversation_key': info.conversation_key, **extra})
    state.record_inbound_message_event(event)


def finish(state, claim, text, action='finish'):
    state.complete_task(task_id=claim['task_id'], worker_id='test', execution_id=claim['execution_id'],
                        result={'action': action, 'result': {'text': text}})


def configure(client, mode, length=50):
    settings = {'mode': mode, 'max_length': length}
    assert client.put(BASE + '/settings', json=settings).json() == settings


def test_inbound_response_and_other_clients_see_the_same_title(case):
    state, sid, client = case
    payload = {'conversation_key': 'web:owner', 'channel': 'web', 'text': '  第一条\n消息 ',
               'user_input': True, 'use_branch': False}
    response = client.post('/v1/inbound', json=payload)
    assert response.is_success, response.text
    assert response.json()['title'] == '第一条 消息'
    assert response.json()['title_revision'] == '1'
    with client.websocket_connect('/v1/ws') as first, client.websocket_connect('/v1/ws') as second:
        for ws in (first, second):
            ws.send_json({'notification_sync': True})
            assert ws.receive_json()['type'] == 'notification_ready'
        saved = client.put(f'/v1/sessions/{sid}/title', json={'title': '两端一致'})
        assert saved.is_success and saved.json()['title_revision'] == '2'
        for ws in (first, second):
            event = ws.receive_json()
            assert event['type'] == 'session_title_changed' and event['payload'] == saved.json()


def test_defaults_and_settings(case, tmp_path):
    state, sid, client = case
    assert client.get(BASE + '/settings').json() == {'mode': 'first-message', 'max_length': 50}
    assert client.get(BASE + '/web/settings.html').status_code == 200
    for length in (0, True, 121, '50'):
        assert client.put(BASE + '/settings', json={'mode': 'manual', 'max_length': length}).status_code == 422
    assert client.put(BASE + '/settings', json={'mode': 'x', 'max_length': 1}).status_code == 422
    send(state, sid, '   一\x00\n  二\u200b👩‍💻' + '三' * 60)
    info = state.sessions[sid]
    assert info.title == '一 二👩‍💻' + '三' * 44 and info.title_source == 'first_message'
    finish(state, state.assign_next_task(worker_id='test'), 'answer')
    send(state, sid, '不要再生成标题')
    assert info.title_revision == '1'
    assert not any(t.node_id == NODE for t in state.tasks.values())
    configure(client, 'manual')
    assert not state.hook_registry.unload_plugin('session_title')['errors']
    load_single_builtin(state.hook_registry, 'session_title', context=state._supervisor_ctx)
    other = state.get_or_create_session(channel='web', conversation_key='web:other', entry_node_id='main')
    send(state, other, 'manual mode')
    assert state.sessions[other].title_source == 'manual' and not state.sessions[other].title
    del client.headers['Authorization']
    assert client.get(BASE + '/settings').status_code in (401, 403)
    assert client.post(BASE + '/regenerate', json={'session_id': other}).status_code in (401, 403)


@pytest.mark.parametrize('channel', ['discord', 'onebot', 'web'])
def test_no_automatic_naming_for_non_web_or_historical(case, channel):
    state, sid, client = case
    configure(client, 'model')
    if channel != 'web':
        sid = state.get_or_create_session(channel=channel, conversation_key=channel + ':test', entry_node_id='main')
        state.sessions[sid].title_source = 'new'  # Channel must win over a misleading marker.
    else:
        state.sessions[sid].title_source = ''
    send(state, sid, 'ignored', channel='web')
    finish(state, state.assign_next_task(worker_id='test'), 'answer')
    assert state.sessions[sid].title_revision == '0'
    assert not any(t.node_id == NODE for t in state.tasks.values())
    if channel != 'web':
        assert client.post(BASE + '/regenerate', json={'session_id': sid}).status_code == 404


@pytest.mark.parametrize('outcome', ['completed', 'late', 'failed', 'invalid', 'unload'])
def test_single_background_task_and_cleanup(case, tmp_path, outcome):
    state, sid, client = case
    configure(client, 'model', 6)
    send(state, sid, 'first question')
    assert state.sessions[sid].title == 'first'
    assert len(state.tasks) == 1
    finish(state, state.assign_next_task(worker_id='test'), 'answer')
    claim = state.assign_next_task(worker_id='test')
    task = state.tasks[claim['task_id']]
    assert task.node_id == NODE and task.session_id != sid
    assert task.input['_system_task'] and not task.input['use_context']
    assert json.loads(task.input['instruction']) == {'question': 'first question', 'answer': 'answer', 'max_length': 6}
    node = load_node(tmp_path, NODE)
    assert node.control_tools == 'none' and node.tool_access.mode == 'none'
    store = ConversationStore(tmp_path / 'data/conversations')
    store.append(task.session_id, Message('private', 'user', 'system task only'))
    if outcome == 'late':
        state.set_session_title(sid, 'mine', 'manual')
    elif outcome == 'unload':
        assert not state.hook_registry.unload_plugin('session_title')['errors']
    finish(state, claim, 'bad\nmultiline' if outcome == 'invalid' else '“新标题示例文字”',
           'fail' if outcome == 'failed' else 'finish')
    assert state.sessions[sid].title == {'completed': '新标题示例文', 'late': 'mine'}.get(outcome, 'first')
    assert task.task_id not in state.execution_runtime._watched
    assert not store.load(task.session_id)
    assert len([e for e in state.eventlog.events if e['type'] == 'outbound_message']) == 1
    assert not any(e for e in state.eventlog.events if e['session_id'] == sid and e['type'] == 'system_notice')
    send(state, sid, 'second')
    finish(state, state.assign_next_task(worker_id='test'), 'second answer')
    assert len([t for t in state.tasks.values() if t.node_id == NODE]) == 1


@pytest.mark.parametrize('action', ['fail', 'cancelled', 'manual'])
def test_skip_generation_if_no_eligible_first_reply(case, action):
    state, sid, client = case
    configure(client, 'model')
    send(state, sid, 'temporary')
    if action == 'manual':
        state.set_session_title(sid, 'early edit', 'manual')
    finish(state, state.assign_next_task(worker_id='test'), 'answer', 'finish' if action == 'manual' else action)
    send(state, sid, 'next')
    finish(state, state.assign_next_task(worker_id='test'), 'next answer')
    assert state.sessions[sid].title == ('early edit' if action == 'manual' else 'temporary')
    assert not any(task.node_id == NODE for task in state.tasks.values())


def test_restart_releases_only_unfinished_title_work(case, tmp_path):
    state, sid, client = case
    configure(client, 'model')
    send(state, sid, 'fallback')
    finish(state, state.assign_next_task(worker_id='test'), 'answer')
    claim = state.assign_next_task(worker_id='test')
    store = ConversationStore(tmp_path / 'data/conversations')
    store.append(claim['session_id'], Message('private', 'user', 'pending system instruction'))
    restarted = boot(tmp_path, 'restart')
    load_single_builtin(restarted.hook_registry, 'session_title', context=restarted._supervisor_ctx)
    try:
        restarted.execution_runtime.mark_ready()
        assert claim['task_id'] not in restarted.execution_runtime._watched
        assert not store.load(claim['session_id'])
        assert restarted.sessions[sid].title == 'fallback'
    finally:
        restarted.hook_registry.unload_plugin('session_title')


def test_regenerate_only_on_explicit_root_and_with_first_turn(case, tmp_path):
    state, sid, client = case
    state.sessions[sid].title_source = ''
    url = BASE + '/regenerate'
    branch, _ = state._create_entry_branch_locked(sid, 777)
    child, _ = state.get_or_create_child_session(sid, 'main', '', 'fresh')
    for excluded in (branch, child, 'missing'):
        assert client.post(url, json={'session_id': excluded}).status_code == 404
    assert client.post(url, json={'session_id': sid}).status_code == 409
    ConversationStore(tmp_path / 'data/conversations').append_batch(sid, [
        Message('callback', 'user', 'ignore', meta={'child_task_id': 'abc'}),
        Message('u', 'user', [{'type': 'text', 'text': 'first\n[Attached images: private.png]'},
                              {'type': 'text', 'text': '[Attached file: report]\nprivate body'},
                              {'type': 'image_url', 'url': 'ignore'}]),
        Message('t', 'tool', 'ignore'),
        Message('a', 'assistant', '', tool_calls=[{'name': 'finish', 'arguments': {'text': 'final'}}]),
        Message('u2', 'user', 'ignore'),
    ])
    tid = client.post(url, json={'session_id': sid}).json()['task_id']
    assert client.post(url, json={'session_id': sid}).status_code == 409
    instruction = json.loads(state.tasks[tid].input['instruction'])
    assert instruction == {'max_length': 50, 'question': 'first', 'answer': 'final'}
    finish(state, state.assign_next_task(worker_id='test'), '重新生成')
    assert state.sessions[sid].title == '重新生成' and state.sessions[sid].title_source == 'model'
