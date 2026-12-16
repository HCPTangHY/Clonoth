"""Web history pages, attachment copies and workspace isolation."""
from __future__ import annotations

import asyncio
import os
import time
from threading import RLock
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from engine.attachments import resolve_safe_attachment_source
from engine.conversation_store import ConversationStore, Message, MessageType
from engine.inference.pseudo_handlers import _handle_pseudo_tool
from providers.tool_format import ParsedToolCall, create_tool_formatter
from supervisor import admin_api
from supervisor.api import create_app
from supervisor.config_store import ConfigStore
from supervisor.eventlog import EventLog
from supervisor.policy import PolicyEngine
from supervisor.session import SessionMixin
from supervisor.types import SafetyLevel
from supervisor.state import SupervisorState


@pytest.fixture
def web(tmp_path, monkeypatch):
    root = tmp_path / 'runtime'
    project = tmp_path / 'project'
    project.mkdir()
    (root / 'data').mkdir(parents=True)
    monkeypatch.setattr(admin_api, '_admin_token', 'test-history-token')
    monkeypatch.setattr(admin_api, '_web_auth', None)
    state = SupervisorState(workspace_root=root, policy=PolicyEngine(workspace_root=root),
                            eventlog=EventLog(root / 'data/events.jsonl', 'history'))
    app = create_app(state=state, process_manager=None, config_store=ConfigStore(path=root / 'data/config.yaml'))
    with TestClient(app) as client:
        client.headers['Authorization'] = 'Bearer test-history-token'
        sid = client.post('/v1/sessions/get_or_create', json={'channel': 'web', 'conversation_key': 'web:page'}).json()['session_id']
        api = f'/v1/sessions/{sid}'
        assert client.put(api + '/workspace', json={'name': 'project', 'path': str(project)}).is_success
        yield SimpleNamespace(client=client, sid=sid, state=state, api=api, root=root, project=project,
                              store=ConversationStore(root / 'data/conversations'))


def test_attachment_paths_keep_ide_scope_and_legacy_reads(web):
    path = 'data/attachments/owner/example.txt'
    runtime = web.root / path
    runtime.parent.mkdir(parents=True)
    runtime.write_bytes(b'runtime')
    local = web.project / path
    url = web.api + '/file'
    params = {'path': path, 'source': 'attachment'}
    assert web.client.get(url, params=params, headers={'Authorization': ''}).status_code == 401
    assert web.client.get(url, params=params).content == b'runtime'
    assert web.client.get(url, params={'path': path}).content == b'runtime'
    assert resolve_safe_attachment_source(path, web.root, workspace=web.project) == runtime
    assert web.client.get('/v1/attachments/file', params={'session_id': web.sid, 'path': path}).content == b'runtime'
    local.parent.mkdir(parents=True)
    local.write_bytes(b'workspace')
    assert web.client.get(url, params={'path': path}).content == b'workspace'
    assert web.client.get(url, params=params).content == b'runtime'
    runtime.unlink()
    assert web.client.get(url, params=params).status_code == 404


def test_attachment_source_cannot_expand_read_access(web):
    directory = web.root / 'data/attachments/owner'
    directory.mkdir(parents=True)
    (web.project / '.env').write_bytes(b'blocked')
    (directory / 'api_key.txt').write_bytes(b'blocked')
    (directory / 'secret.txt').write_bytes(b'blocked')
    (directory / 'link.txt').symlink_to(web.project / '.env')
    os.link(directory / 'secret.txt', directory / 'alias.txt')
    for name in ('api_key.txt', 'alias.txt', 'link.txt', '../../config.yaml'):
        for source in ('attachment', ''):
            resp = web.client.get(web.api + '/file', params={'path': 'data/attachments/owner/' + name, 'source': source})
            assert resp.status_code == 403, (name, source, resp.text)
    for path in ('.env', '../runtime/data/config.yaml', 'data/temp/ok.txt', str(directory / 'link.txt')):
        resp = web.client.get(web.api + '/file', params={'path': path, 'source': 'attachment'})
        assert resp.status_code == 403


def test_attachment_source_honors_runtime_read_policy(web):
    rel = 'data/attachments/owner/file.txt'
    runtime = web.root / rel
    runtime.parent.mkdir(parents=True)
    runtime.write_bytes(b'restricted')
    decision = SimpleNamespace(safety_level=SafetyLevel.approval_required, reason='custom rule')
    with patch.object(web.state.policy, 'evaluate_read_file', return_value=decision) as policy:
        for source in ('attachment', ''):
            response = web.client.get(web.api + '/file', params={'path': rel, 'source': source})
            assert response.status_code == 403
            policy.assert_called_with(path=str(runtime), workspace=web.root)


def test_browser_download_grant_is_single_use_and_file_scoped(web):
    path = 'data/attachments/s/export.bin'
    stored = web.root / path
    stored.parent.mkdir(parents=True)
    stored.write_bytes(b'browser transfer')
    issue = web.api + '/download-ticket'
    download = '/v1/attachments/download'
    params = {'path': path, 'source': 'attachment'}
    body = {'name': '导出 文件.zip'}
    anonymous = {'Authorization': ''}
    assert web.client.post(issue, params=params, json=body, headers=anonymous).status_code == 401
    assert web.client.post(issue, params={'path': 'data/config.yaml', 'source': 'attachment'}, json=body).status_code == 403
    response = web.client.post(issue, params=params, json=body)
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    ticket = response.json()
    assert list(ticket) == ['ticket'] and len(ticket['ticket']) == 43
    assert web.client.post(download, params=ticket, headers=anonymous).status_code == 401
    assert web.client.post(download, data={'ticket': 'x' * 256}, headers=anonymous).status_code == 400
    assert web.client.post(download, data={**ticket, 'path': 'another.zip'}, headers=anonymous).status_code == 401
    assert web.client.post(download, data={'ticket': 'test-history-token'}, headers=anonymous).status_code == 401
    assert web.client.post(download, data=ticket, headers={**anonymous, 'origin': 'https://foreign.invalid'}).status_code == 403
    result = web.client.post(download, data=ticket, headers=anonymous)
    assert result.status_code == 200 and result.content == stored.read_bytes()
    assert result.headers['content-length'] == str(stored.stat().st_size)
    assert result.headers['content-type'] == 'application/octet-stream'
    assert result.headers['content-disposition'] == "attachment; filename*=utf-8''%E5%AF%BC%E5%87%BA%20%E6%96%87%E4%BB%B6.zip"
    assert web.client.post(download, data=ticket, headers=anonymous).status_code == 401


def test_browser_download_rechecks_policy_and_expiry(web):
    (web.project / 'demo.zip').write_bytes(b'archive')

    def grant():
        return web.client.post(web.api + '/download-ticket', params={'path': 'demo.zip'}, json={'name': 'demo.zip'}).json()

    url = '/v1/attachments/download'
    ticket = grant()
    with patch.object(web.state.policy, 'evaluate_read_file', return_value=SimpleNamespace(
            safety_level=SafetyLevel.approval_required, reason='changed policy')):
        assert web.client.post(url, data=ticket).status_code == 403
    ticket = grant()
    with patch('supervisor.api.time', wraps=time) as clock:
        clock.monotonic.return_value = time.monotonic() + 31
        assert web.client.post(url, data=ticket).status_code == 401

    # The JWT has less time left than the default 30-second grant lifetime.
    auth = SimpleNamespace(available=True, setup_completed=True,
                           verify_jwt=lambda token: {'sub': 'test', 'exp': time.time() + 3})
    with patch.object(admin_api, '_web_auth', auth):
        ticket = grant()
    assert 'ticket' in ticket
    with patch('supervisor.api.time', wraps=time) as clock:
        clock.monotonic.return_value = time.monotonic() + 5
        assert web.client.post(url, data=ticket).status_code == 401


def test_intermediate_reply_keeps_the_delivered_copy_across_pages(web):
    original = web.project / 'example.txt'
    original.write_bytes(b'first')
    events = []

    async def emit(kind, payload):
        events.append((kind, payload))

    args = {'text': 'preview', 'attachment_paths': [original.name]}
    call = ParsedToolCall(id='call-1', name='intermediate_reply', arguments=args)
    web.store.append(web.sid, Message(id='reply', role='assistant', content='', source_task_id='task',
                                    tool_calls=[vars(call)], meta={'llm_request_id': 'request'}))
    ctx = SimpleNamespace(workspace_root=web.root, workspace=web.project, session_id=web.sid,
                          task_id='task', emit_event=emit, current_llm_request_id='request', conversation_store=web.store)
    loop = SimpleNamespace(rctx=ctx, node=SimpleNamespace(id='node'), messages=[], formatter=create_tool_formatter('native'))
    asyncio.run(_handle_pseudo_tool(loop, call, 0))
    assert events[0][0] == 'intermediate_reply'
    delivered = events[0][1]['attachments']
    original.write_bytes(b'changed')
    result = web.client.get(web.api + '/history', params={'limit': 1}).json()
    assert result['has_more'] and result['total'] == 2
    assert result['messages'][0]['tool_attachments'] == delivered
    page = web.client.get(web.api + '/history', params={'limit': 1, 'offset': 1}).json()
    assert page['messages'][0]['attachments'] == delivered
    assert page['messages'][0]['tool_calls'][0]['arguments'] == args
    assert not page['has_more']
    assert web.client.get(web.api + '/file', params={'path': delivered[0]['path'], 'source': 'attachment'}).content == b'first'


def test_pages_use_offsets_and_refresh_on_append_replace_and_branch_merge(tmp_path):
    store = ConversationStore(tmp_path / 'data/conversations')
    branches = set()
    state = SimpleNamespace(workspace_root=tmp_path, _lock=RLock(), _entry_branch_ids_for_parent_locked=lambda _: branches)

    def page(offset=0, task=None):
        messages, total, more = SessionMixin.session_history_page(state, session_id='s', limit=2, offset=offset, task_id=task)
        return [m['id'] for m in messages], total, more

    def row(i, task='a'):
        return Message(id=str(i), created_at=f'{i:03d}', role='user', content='x' * 1024, source_task_id=task)

    store.append_batch('s', [row(i) for i in range(100)] + [Message(id='private', role='user', content='hidden',
                                                                   message_type=MessageType.DYNAMIC_CONTEXT)])
    assert page() == (['98', '99'], 100, True)
    with patch.object(Message, 'from_dict', wraps=Message.from_dict) as decode:
        assert page(2) == (['96', '97'], 100, True)
        assert decode.call_count == 2
    store.append('s', row(101, 'b'))
    assert page() == (['99', '101'], 101, True)
    store.append_batch('branch', [row(99), row(100, 'b')])
    branches.add('branch')
    assert page() == (['100', '101'], 102, True)
    assert page(task='b') == (['100', '101'], 2, False)
    assert page(102) == ([], 102, False)
    branches.clear()
    assert page() == (['99', '101'], 101, True)
    store.replace_all('s', [row(1), row(2)])
    assert page() == (['1', '2'], 2, False)
    store.replace_all('s', [row(8), row(9)])
    assert page() == (['8', '9'], 2, False)
    store.delete('s')
    assert page() == ([], 0, False)


def test_history_snapshot_handles_concurrent_changes(tmp_path):
    store = ConversationStore(tmp_path / 'data/conversations')
    state = SimpleNamespace(workspace_root=tmp_path, _lock=RLock(), _entry_branch_ids_for_parent_locked=lambda _: [])
    store.append('s', Message('a', 'user', 'original'))
    read = ConversationStore.history_records

    def append_while_reading(path, size):
        store.append('s', Message('b', 'assistant', 'another answer'))
        yield from read(path, size)

    with patch.object(ConversationStore, 'history_records', append_while_reading):
        page, total, more = SessionMixin.session_history_page(state, session_id='s', limit=1)
        assert total == 1 and page[0]['id'] == 'a' and not more

    def compact_while_reading(path, size):
        yield from read(path, size)
        if size == before:
            store.replace_all('s', [Message('summary', 'user', 'summary', message_type='summary')])

    before = store._path('s').stat().st_size
    with patch.object(ConversationStore, 'history_records', compact_while_reading):
        page, total, more = SessionMixin.session_history_page(state, session_id='s', limit=1)
        assert total == 1 and page[0]['message_type'] == 'summary' and not more


def test_reused_call_ids_empty_attachments_and_hidden_results(web):
    rows = [
        Message('a', 'assistant', '', tool_calls=[{'name': 'finish', 'id': 'x'}, {'name': 'other', 'id': 'y'}]),
        Message('b', 'tool', 'rejected', tool_call_id='x', name='finish'),
        Message('c', 'tool', 'rejected', tool_call_id='y', name='other'),
        Message('d', 'assistant', '', tool_calls=[{'name': 'finish', 'id': 'x', 'arguments': {'attachment_paths': ['missing.txt']}}]),
        Message('e', 'tool', 'ok', tool_call_id='x', name='finish', meta={'tool_result_attachments': []}),
    ]
    web.store.append_batch(web.sid, rows)
    url = web.api + '/history'
    first = web.client.get(url, params={'limit': 1, 'offset': 3}).json()
    assert first['messages'][0]['tool_result_visibility'] == 'hidden'
    page = web.client.get(url, params={'limit': 0, 'offset': 4}).json()
    assert page['total'] == 5 and not page['has_more']
    assert page['messages'][3]['attachments'] == []
    assert 'tool_rejected' not in page['messages'][4]
