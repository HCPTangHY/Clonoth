"""Title storage and manual editing work even without the naming plugin."""
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from supervisor import admin_api
from supervisor.api import create_app
from supervisor.config_store import ConfigStore
from test_member_runtime import boot, env


def test_rename_and_reopen_without_plugin(env, tmp_path, monkeypatch):
    runtime, state, sid = env
    monkeypatch.setattr(admin_api, '_admin_token', 'title-test')
    monkeypatch.setattr(admin_api, '_web_auth', None)
    app = create_app(state=state, process_manager=None, config_store=ConfigStore(path=tmp_path / 'data/config.yaml'))
    base = '/v1/sessions'
    url = f'{base}/{sid}/title'
    original = state.sessions[sid].updated_at
    with TestClient(app) as client:
        assert client.put(url, json={'title': 'unauthorized'}).status_code in (401, 403)
        client.headers['Authorization'] = 'Bearer title-test'
        for invalid in ('', '   ', 'x' * 121, 'bad\x00', None, 1):
            assert client.put(url, json={'title': invalid}).status_code == 422
        assert client.put(f'{base}/missing/title', json={'title': 'none'}).status_code == 404
        dc = state.get_or_create_session(channel='discord', conversation_key='discord:test')
        branch, _ = state._create_entry_branch_locked(sid, 77)
        for excluded in (dc, branch):
            assert client.put(f'{base}/{excluded}/title', json={'title': 'no'}).status_code == 409
        result = client.put(url, json={'title': '  多端\n 同步  ', 'title_source': 'model'}).json()
        assert result == {'session_id': sid, 'title': '多端 同步', 'title_source': 'manual', 'title_revision': '1'}
        listed = next(row for row in client.get(base).json() if row['session_id'] == sid)
        opened = client.post(f'{base}/get_or_create', json={'conversation_key': 'web:owner'}).json()
        for key, value in result.items():
            assert listed[key] == opened[key] == value
        assert state.sessions[sid].updated_at == original
        assert [event['payload'] for event in state.eventlog.events if event['type'] == 'session_title_changed'] == [result]
        assert runtime.update_title(sid, 'stale', 'model', '0') is None
    restored = boot(tmp_path, 'restart').sessions[sid]
    assert restored.title == '多端 同步' and restored.title_revision == '1'
    assert restored.title_source == 'manual' and restored.updated_at == original


def test_title_failure_does_not_publish_or_invalidate(env):
    runtime, state, sid = env
    with patch.object(state._session_store, '_flush', side_effect=OSError('read-only')):
        with pytest.raises(OSError):
            state.set_session_title(sid, 'edit', 'manual')
    assert state._session_store._registry[sid]['title_revision'] == '0'
    assert not any(event['type'] == 'session_title_changed' for event in state.eventlog.events)
    assert runtime.update_title(sid, '初始标题', 'first_message', '0')['title_revision'] == '1'
    # Even an identical manual edit supersedes a pending model request.
    state.set_session_title(sid, '初始标题', 'manual')
    assert runtime.update_title(sid, '迟到的标题', 'model', '1') is None
    assert state.sessions[sid].title_source == 'manual'


def test_unmarked_historical_sessions_stay_unmarked(env, tmp_path):
    _, state, sid = env
    row = state._session_store._registry[sid]
    for key in ('title', 'title_source', 'title_revision'):
        del row[key]
    state._session_store._flush(raise_errors=True)
    restarted = boot(tmp_path, 'restart')
    assert restarted.get_or_create_session(channel='web', conversation_key='web:owner') == sid
    assert restarted.sessions[sid].title_fields() == {'title': '', 'title_source': '', 'title_revision': '0'}
    assert 'title' not in restarted._session_store._registry[sid]
    new = restarted.get_or_create_session(channel='web', conversation_key='web:new')
    assert restarted.sessions[new].title_source == 'new'
