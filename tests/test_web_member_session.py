"""Session APIs expose durable members, never inferring them from names."""
from fastapi.testclient import TestClient

from supervisor import admin_api
from supervisor.api import create_app
from supervisor.config_store import ConfigStore
from test_member_runtime import env


def test_web_reply_to_dispatch_uses_only_validated_child_node(env, tmp_path, monkeypatch):
    runtime, state, owner = env
    monkeypatch.setattr(admin_api, '_admin_token', 'member-web-test')
    monkeypatch.setattr(admin_api, '_web_auth', None)
    app = create_app(state=state, process_manager=None, config_store=ConfigStore(path=tmp_path / 'data/config.yaml'))
    with TestClient(app) as client:
        client.headers['Authorization'] = 'Bearer member-web-test'
        dispatch = dict(channel='agent', conversation_key='agent:child', entry_node_id='main',
                        dispatch_origin={'parent_session_id': owner}, dispatch_context_mode='accumulate',
                        text='dispatch', use_branch=False)
        sid = client.post('/v1/inbound', json=dispatch).json()['session_id']
        assert not state.sessions[sid].entry_node_id
        reply = dict(channel='web', session_id=sid, conversation_key=sid, user_input=True,
                     text='reply', use_branch=False)
        root = state.get_or_create_session(channel='web', conversation_key='web:unbound')
        member = runtime.ensure_member_session(owner, 'main', 'readonly')['session_id']
        assert client.post('/v1/inbound', json={**reply, 'session_id': root}).status_code == 422
        assert client.post('/v1/inbound', json={**reply, 'session_id': member}).status_code == 409
        assert client.post('/v1/inbound', json={**reply, 'entry_node_id': 'absent'}).status_code == 422
        node = tmp_path / 'config/nodes/main.yaml'
        node.write_text('id: main\ntype: ai\nswitchable: false\n')
        assert client.post('/v1/inbound', json=reply).status_code == 422
        assert not state.sessions[sid].entry_node_id
        node.write_text('id: main\ntype: ai\n')
        sent = client.post('/v1/inbound', json=reply)
        assert sent.status_code == 200, sent.text
        assert sent.json()['session_id'] == sid
        task = state.tasks[state._task_order[-1]]
        assert task.session_id == sid and task.node_id == 'main' and task.input['instruction'] == 'reply'
        assert state.sessions[sid].entry_node_id == 'main'


def test_read_only_member_navigation(env, tmp_path, monkeypatch):
    runtime, state, owner = env
    other = state.get_or_create_session(channel='web', conversation_key='web:other')
    ordinary, _ = state.get_or_create_child_session(owner, 'main', 'member:looks-like-one', 'fresh')
    direct = runtime.ensure_member_session(owner, 'main', 'A')['session_id']
    second = runtime.ensure_member_session(direct, 'main', 'B')['session_id']
    nested = runtime.ensure_member_session(second, 'main', 'C')['session_id']
    monkeypatch.setattr(admin_api, '_admin_token', 'member-web-test')
    monkeypatch.setattr(admin_api, '_web_auth', None)
    app = create_app(state=state, process_manager=None, config_store=ConfigStore(path=tmp_path / 'data/config.yaml'))
    with TestClient(app) as client:
        client.headers['Authorization'] = 'Bearer member-web-test'
        base = '/v1/sessions'
        rows = {r['session_id']: r['member_session'] for r in client.get(base).json()}
        assert rows[direct] and rows[nested] and not rows[owner]
        assert client.get(f'{base}/{nested}/history').json()['member_session'] is True
        children = f'{base}/{owner}/children'
        rows = {r['session_id']: r for r in client.get(children).json()}
        assert rows[direct]['member_session'] and rows[direct]['context_key'] == 'member:A'
        assert not rows[ordinary]['member_session'] and nested not in rows
        assert client.get(children, params={'member_id': nested}).json() == [
            {'session_id': nested, 'route_parent_session_id': owner, 'member_session': True}]
        for target in (ordinary, owner, other, 'missing'):
            assert client.get(children, params={'member_id': target}).json() == []
        assert client.get(f'{base}/{other}/children', params={'member_id': nested}).json() == []
        state._session_store._registry[second]['reset'] = True
        assert client.get(children, params={'member_id': nested}).json() == []
