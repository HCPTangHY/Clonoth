"""Table Web API with real Supervisor sessions, tasks and persisted documents."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from engine.builtin.agent_table.routes import make_router
from engine.builtin.agent_table.service import TableService
from supervisor import admin_api
from test_agent_table import case, claim, finish, spawn


@pytest.fixture
def web(case, monkeypatch):
    monkeypatch.setattr(admin_api, '_admin_token', 'table-test')
    monkeypatch.setattr(admin_api, '_web_auth', None)
    app = FastAPI()
    app.include_router(make_router(case.rt, case.service))
    with TestClient(app, headers={'Authorization': 'Bearer table-test'}) as client:
        client.params = {'session_id': case.owner['session_id']}
        yield client


def test_nested_web_groups_follow_member_sessions(case, web):
    root = spawn(case, case.owner, 1)
    child = spawn(case, claim(case), 1, 'child')
    leaf = spawn(case, claim(case), 1, 'leaf')
    other = spawn(case, case.owner, 1, 'other')
    rows = {row['id']: row for row in web.get('/tables').json()['tables']}
    for top in (root, other):
        assert rows[top['id']]['parent_member_id'] == ''
        assert rows[top['id']]['root_id'] == top['id']
    for table, parent in ((child, root), (leaf, child)):
        for row in (rows[table['id']], web.get('/tables/' + table['id']).json()):
            assert row['root_id'] == root['id']
            assert row['parent_id'] == parent['id']
            assert row['parent_member_id'] == parent['members'][0]['session_id']


def test_web_tree_owner_and_generation(case, web):
    parent = spawn(case, case.owner)
    child = spawn(case, claim(case), 1, 'nested')
    other = spawn(case, case.owner, 1, 'new')
    url = '/tables/' + child['id']
    assert web.get('/tables', headers={'Authorization': ''}).status_code == 401
    rows = web.get('/tables').json()['tables']
    assert [t['id'] for t in rows] == [other['id'], child['id'], parent['id']]
    assert [t['parent_id'] for t in rows] == ['', parent['id'], '']
    assert [m['status'] for m in rows[-1]['members']] == ['running', 'waiting']
    assert set(rows[-1]['members'][0]) == {'name', 'node', 'session_id', 'status'}
    outsider = case.state.get_or_create_session(channel='web', conversation_key='web:other')
    command = {'action': 'pause', 'request_id': 'pause-nested'}
    for sid in (outsider, parent['members'][1]['session_id']):
        assert web.get('/tables', params={'session_id': sid}).json() == {'tables': []}
        assert web.get(url, params={'session_id': sid}).status_code == 404
        assert web.post(url, params={'session_id': sid}, json=command).status_code == 404
    assert web.post(url, json=command).json()['status'] == 'paused'
    assert parent['status'] == 'active'
    assert web.post('/tables/' + parent['id'], json={'action': 'cancel', 'request_id': 'stop'}).status_code == 200
    # Cancelling the parent invalidates its member sessions, not the owner's history.
    assert web.get(url).json()['status'] == 'cancelled'
    assert web.post(url, json={'action': 'resume', 'request_id': 'again'}).status_code == 409
    case.state.cancel_session(case.owner['session_id'])
    assert web.get('/tables').json() == {'tables': []}
    assert web.post(url, json=command).status_code == 404
    assert web.get(url).status_code == 404


def test_web_observation_and_messages(case, web):
    t = spawn(case, case.owner)
    url = '/tables/' + t['id']
    a = claim(case)
    op = case.service.operate
    op(a, 'table_todo', {'action': 'create', 'title': 'test'}, 'todo')
    op(a, 'table_result', {'document': 'notes', 'revision': 0, 'text': 'note'}, 'write')
    case.service.record_usage(a['session_id'], a['task_id'], {'request_id': 'r', 'usage': {'prompt_tokens': 7}})
    post = {'action': 'message', 'request_id': 'one', 'text': 'FYI @B'}
    assert web.post(url, json=post).status_code == 200
    case.service.tick()
    assert not case.state.assign_next_task(worker_id='test')
    op(a, 'table_post', {'pin': 1}, 'pin')
    direct = {**post, 'request_id': 'two', 'mentions': ['B']}
    for _ in range(2):
        assert web.post(url, json=direct).status_code == 200
        case.service.tick()
    assert claim(case)['session_id'] == t['members'][1]['session_id'] and t['inputs'] == 2
    page = web.get(url, params={'limit': 1}).json()
    assert page['has_more'] and page['messages'][0]['mentions'] == [] and page['pins'] == [1]
    assert 'request_id' not in page['messages'][0] and '_web_requests' not in page
    assert page['done'] == 0 and page['total'] == 1 and page['todos'][0]['title'] == 'test'
    assert page['first_request_usage'] == page['usage'] == page['member_usage']['A']
    assert page['notes'] == {'revision': 1, 'text': 'note'}
    assert page['result'] == {'revision': 0, 'text': ''}
    last = web.get(url, params={'after': 1}).json()
    assert not last['has_more'] and last['messages'][0]['mentions'] == ['B']
    assert op(a, 'table_todo', {}, 'list')['unread'] == 2
    assert web.get(url, params={'limit': 201}).status_code == 422
    for invalid in ({**post, 'text': 'changed'}, {**direct, 'mentions': ['C'], 'request_id': 'three'},
                    {**direct, 'sender': 'A'}, {'action': 'pause'}, {'action': 'other', 'request_id': 'abc'}):
        assert web.post(url, json=invalid).status_code == 422


def test_web_controls_and_history(case, web):
    t = spawn(case, case.owner)
    url = '/tables/' + t['id']
    for action, status in [('pause', 'paused'), ('resume', 'active'), ('pause', 'active'),
                           ('cancel', 'cancelled'), ('cancel', 'cancelled')]:
        assert web.post(url, json={'action': action, 'request_id': action}).json()['status'] == status
    assert web.get(url).json()['status'] == 'cancelled'
    assert web.post(url, json={'action': 'resume', 'request_id': 'late'}).status_code == 409
    case.service.close()
    case.service = TableService(case.rt, case.state.workspace_root, background=False)
    app = FastAPI()
    app.include_router(make_router(case.rt, case.service))
    with TestClient(app, headers=web.headers) as new:
        new.params = web.params
        assert new.post(url, json={'action': 'cancel', 'request_id': 'cancel'}).status_code == 200


def test_web_completed_history(case, web):
    t = spawn(case, case.owner, count=1)
    finish(case, claim(case), 'plan')
    case.service.tick()
    actor = claim(case)
    case.service.operate(actor, 'table_result', {'text': 'report', 'revision': 0}, 'doc')
    finish(case, actor, 'work')
    finish(case, claim(case), 'review')
    url = '/tables/' + t['id']
    detail = web.get(url).json()
    assert detail['result']['text'] == 'report' and detail['status'] == 'completed'
    assert web.post(url, json={'action': 'message', 'text': 'late', 'request_id': 'late'}).status_code == 409
    case.state._session_store.on_session_reset(case.owner['session_id'])
    assert web.get('/tables').status_code == 404
    assert web.get(url).status_code == 404
