"""Real routes, independent registries and disposable archives; no live models."""
import base64
import io
import json
import time
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo

import pytest
from fastapi.testclient import TestClient

from engine.attachments import build_multimodal_content, prepare_messages_for_llm
from engine.conversation_store import ConversationStore, Message
from supervisor import admin_api
from supervisor.api import create_app
from supervisor.config_store import ConfigStore
from supervisor.eventlog import EventLog
from supervisor.policy import PolicyEngine
from supervisor.state import SupervisorState
from supervisor.types import SafetyLevel


@contextmanager
def instance(root):
    data = root / 'data'
    data.mkdir(parents=True, exist_ok=True)
    st = SupervisorState(workspace_root=root, policy=PolicyEngine(workspace_root=root),
                         eventlog=EventLog(data / 'events.jsonl', 'transfer'))
    app = create_app(state=st, process_manager=None, config_store=ConfigStore(path=data / 'config.yaml'))
    with TestClient(app) as client:
        client.headers['Authorization'] = 'Bearer transfer-test'
        yield SimpleNamespace(st=st, root=root, client=client, store=ConversationStore(data / 'conversations'))


@pytest.fixture
def source(tmp_path, monkeypatch):
    monkeypatch.setattr(admin_api, '_admin_token', 'transfer-test')
    monkeypatch.setattr(admin_api, '_web_auth', None)
    with instance(tmp_path / 'source') as src:
        src.sid = src.st.get_or_create_session(channel='discord', conversation_key='discord:private-channel')
        src.url = f'/v1/sessions/{src.sid}/export'
        yield src


@pytest.fixture
def web_history(source):
    sid = source.st.get_or_create_session(channel='web', conversation_key='web:original')
    info = source.st.sessions[sid]
    info.workspace = {'name': 'alpha'}
    info.provider_override = {'provider': 'demo', 'model': 'mini', 'api_key': 'private'}
    info.entry_node_id = 'test.coder'
    source.store.append_batch(sid, [
        Message('u', 'user', 'first', meta={'source_inbound_seq': 12}),
        Message('a', 'assistant', '', source_task_id='t', meta={'llm_request_id': 'r'},
                tool_calls=[{'id': 'end', 'name': 'finish', 'arguments': {'text': 'done'}}]),
        Message('f', 'tool', 'ok', source_task_id='t', tool_call_id='end', name='finish'),
        Message('u2', 'user', 'second'),
    ])
    source.sid = sid
    source.url = f'/v1/sessions/{sid}'
    return source


def test_history_fork_and_workspace(web_history):
    src = web_history
    client = src.client
    path = src.url + '/history/fork'
    anchor = dict(role='assistant', llm_request_id='r')
    response = client.post(path, json=anchor)
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview['keep'] == 3 and preview['remove'] == 1
    src.st.plugin_admin_unload('session_transfer')
    response = client.post(path, json={**anchor, 'version': preview['version']})
    assert response.status_code == 200, response.text
    row = response.json()
    fork = row['session_id']
    assert fork != src.sid and row['workspace_name'] == 'alpha' and row['channel'] == 'web'
    info = src.st.sessions[fork]
    assert row['title'] == info.title == '分叉 · original'
    assert row['title_source'] == info.title_source == 'fork'
    assert row['title_revision'] == info.title_revision == '0'
    assert info.entry_node_id == 'test.coder' and info.provider_override == {'provider': 'demo', 'model': 'mini'}
    assert not info.approval_rules and info.workspace == {'name': 'alpha'}
    copied = src.store.load(fork)
    assert [m.content for m in copied] == ['first', '', 'ok']
    assert copied[0].id != 'u' and copied[1].tool_calls[0]['id'] == copied[2].tool_call_id
    assert len(src.store.load(src.sid)) == 4 and not src.st.tasks
    path = src.url + '/new-in-workspace'
    assert client.post(path, json={'workspace_name': 'beta'}).status_code == 409
    nodes = src.root / 'config/nodes'
    nodes.mkdir(parents=True, exist_ok=True)
    (nodes / 'chosen.yaml').write_text('id: chosen\ntype: ai\n')
    assert client.post(path + '?entry_node_id=unknown', json={'workspace_name': 'alpha'}).status_code == 422
    new = client.post(path + '?entry_node_id=chosen', json={'workspace_name': 'alpha'}).json()
    new_info = src.st.sessions[new['session_id']]
    assert new_info.entry_node_id == 'chosen'
    assert new['title'] == new_info.title == ''
    assert new['title_source'] == new_info.title_source == 'new'
    assert new['title_revision'] == new_info.title_revision == '0'
    assert not new_info.provider_override and not src.store.load(new_info.session_id)
    assert new_info.workspace == {'name': new['workspace_name']} == {'name': 'alpha'}


def test_title_transfer_and_fork_are_server_owned(web_history):
    src = web_history
    title = '谈论' * 60
    src.st.set_session_title(src.sid, title, 'manual')
    bundle = src.client.get(src.url + '/export').content
    with ZipFile(io.BytesIO(bundle)) as z:
        row = json.loads(z.read('manifest.json'))['sessions'][0]
        assert row['title'] == title
        assert 'title_source' not in row and 'title_revision' not in row
    imported = _import(src, bundle).json()
    path = src.url + '/history/fork'
    anchor = {'role': 'user', 'message_id': 'u'}
    preview = src.client.post(path, json=anchor).json()
    fork = src.client.post(path, json={**anchor, 'version': preview['version']}).json()
    persisted = json.loads((src.root / 'data/sessions.json').read_text())
    for result, name, source in [(imported, title, 'imported'), (fork, ('分叉 · ' + title)[:120], 'fork')]:
        sid = result['session_id']
        for record in (result, src.st.sessions[sid].title_fields(), persisted[sid]):
            assert record['title'] == name and record['title_source'] == source
            assert record['title_revision'] == '0'
    assert src.st.sessions[src.sid].title_source == 'manual'


def test_history_truncate_rechecks_version_and_boundary(web_history):
    src = web_history
    path = src.url + '/history/truncate'
    post = lambda **data: src.client.post(path, json=data)
    user = dict(role='user', source_inbound_seq=12)
    assert post(**user).json()['remove'] == 4
    assert post(role='user', message_id='u2').json()['keep'] == 3
    anchor = dict(role='assistant', message_id='a')
    version = post(**anchor).json()['version']
    src.store.append(src.sid, Message('u3', 'user', 'third'))
    assert post(**anchor, version=version).status_code == 409
    version = post(**anchor).json()['version']
    assert post(**user, version=version).status_code == 409
    assert len(src.store.load(src.sid)) == 5
    assert post(**anchor, version=version).json() == {'removed': 2}
    assert [m.id for m in src.store.load(src.sid)] == ['u', 'a', 'f']
    assert post(**anchor).status_code == 409
    assert post(**user, version=post(**user).json()['version']).json() == {'removed': 3}
    assert not src.store.load(src.sid)


def test_fork_copies_only_selected_attachments_and_skips_dynamic_context(web_history):
    src = web_history
    folder = src.root / 'data/attachments' / src.sid
    folder.mkdir(parents=True)
    messages = []
    for name in ('one', 'two'):
        path = folder / (name + '.txt')
        path.write_text(name)
        messages.append(Message(name, 'user', name, meta={
            'attachments': [{'type': 'file', 'path': path.relative_to(src.root).as_posix(), 'name': path.name}],
        }))
    src.store.append_batch(src.sid, [Message('dynamic', 'user', 'context', message_type='dynamic_context'), *messages])
    path = src.url + '/history/fork'
    anchor = {'role': 'user', 'message_id': 'one'}
    preview = src.client.post(path, json=anchor).json()
    assert preview['keep'] == 5
    result = src.client.post(path, json={**anchor, 'version': preview['version']}).json()
    assert result['attachments'] == 1 and result['messages'] == preview['keep']
    last = src.store.load(result['session_id'])[-1]
    assert last.content == 'one'
    file = src.root / last.meta['attachments'][0]['path']
    assert file.parent.name == result['session_id'] and file.read_text() == 'one'
    assert (folder / 'two.txt').read_text() == 'two'


@pytest.mark.parametrize('operation', ['fork', 'truncate'])
def test_history_ignores_stale_inbound_but_rechecks_live_work(web_history, operation):
    src = web_history
    path = src.url + '/history/' + operation
    point = {'role': 'user', 'message_id': 'u2'}
    # A restored inbound can outlive its task without an outbound reply or ack.
    src.st._inbound_order.append(12)
    src.st._inbound_events[12] = {'session_id': src.sid, 'payload': {'text': 'first'}}
    preview = src.client.post(path, json=point)
    assert preview.status_code == 200, preview.text
    confirmed = {**point, 'version': preview.json()['version']}
    with patch.object(src.st, '_find_active_compactor_for_target_locked', return_value=object()):
        assert src.client.post(path, json=confirmed).status_code == 409
    with patch.object(src.st, '_task_referenced_session_ids_locked', return_value={src.sid}):
        assert src.client.post(path, json=confirmed).status_code == 409
    assert len(src.store.load(src.sid)) == 4
    result = src.client.post(path, json=confirmed)
    assert result.status_code == 200, result.text
    if operation == 'fork':
        assert result.json()['session_id'] != src.sid and result.json()['messages'] == 4
    else:
        assert result.json()['removed'] == 1
    assert 12 in src.st._inbound_events


def test_history_refuses_running_tools_and_interrupted_batches(web_history):
    src = web_history
    path = src.url + '/history/truncate'
    point = {'role': 'user', 'message_id': 'u2'}
    before = src.client.post(path, json=point).json()
    src.st._async_tools['background'] = {'session_id': src.sid, 'status': 'running'}
    assert src.client.post(path, json={**point, 'version': before['version']}).status_code == 409
    src.st._async_tools.clear()
    src.store.append_batch(src.sid, [
        Message('call', 'assistant', '', tool_calls=[{'id': 'unfinished', 'name': 'example'}]),
        Message('next', 'user', 'interrupted'),
    ])
    assert src.client.post(path, json={**point, 'message_id': 'next'}).status_code == 409
    assert len(src.store.load(src.sid)) == 6


def test_history_plugin_guards_and_lifecycle(web_history):
    src = web_history
    path = src.url + '/history/fork'
    anchor = {'role': 'user', 'message_id': 'u'}
    assert src.client.post(path, json=anchor, headers={'Authorization': ''}).status_code == 401
    assert src.client.post(path, json=anchor).json()['keep'] == 1
    src.store.append(src.sid, Message('p', 'user', 'interrupt', meta={'preempt': True}))
    assert src.client.post(path, json={**anchor, 'message_id': 'p'}).status_code == 409
    src.store.append(src.sid, Message('b', 'assistant', '', tool_calls=[{'id': 'c', 'name': 'finish'}]))
    assert src.client.post(path, json=dict(role='assistant', message_id='b')).status_code == 409
    src.st.approvals['pending'] = SimpleNamespace(session_id=src.sid, status='pending')
    assert src.client.post(path, json=anchor).status_code == 409
    src.st.approvals.clear()
    plugins = src.client.get('/v1/plugins').json()['plugins']
    slots = next(p for p in plugins if p['name'] == 'session_actions')['web']['slots']
    assert sorted(s['slot'] for s in slots) == ['message_actions', 'message_actions', 'sidebar_grouping']
    assert all('export default' in s['script'] for s in slots)
    assert src.client.post(src.url + '/retry', json={}).status_code == 400
    src.st.plugin_admin_unload('session_actions')
    assert src.client.post(src.url + '/retry', json={}).status_code == 404
    assert src.client.post(path, json=anchor).status_code == 404
    src.st.plugin_admin_load('session_actions')
    assert src.client.post(src.url + '/retry', json={}).status_code == 400
    assert src.client.post(path, json=anchor).is_success


def _import(target, content):
    return target.client.post('/v1/sessions/import', content=content, headers={'Content-Type': 'application/octet-stream'})


def test_cross_instance_continue_and_restart(source, tmp_path):
    src = source
    sid = src.sid
    src.st._session_store._registry[sid].update(approval_rules={'default_action': 'allow'},
        provider_override={'api_key': 'must-not-leak'}, workspace={'path': '/unsafe'})
    child = 'child_test'
    src.st._session_store.on_child_session_created(child, sid, 'analyst', 'private-context-key')
    src.st.parent_children[sid] = {child}
    src.store.append(child, Message('one', 'user', 'child history'))
    rel = 'data/attachments/web_test/document.txt'
    path = src.root / rel
    path.parent.mkdir(parents=True)
    path.write_bytes(b'my document')
    image = 'data/attachments/web_test/a.png'
    (src.root / image).write_bytes(b'image bytes')
    doc = {'path': rel, 'name': '文档.txt', 'type': 'file'}
    src.store.append_batch(sid, [
        Message('a', 'system', 'must-not-leak'),
        Message('b', 'user', 'must-not-leak', message_type='dynamic_context'),
        Message('c', 'user', 'summary', message_type='summary', source_task_id='compact_summary'),
        Message('d', 'user', [{'type': 'text', 'text': f'[Attached file: 文档.txt | type: text/plain | path: {rel}]'},
                              {'type': 'image_url', 'image_url': {'url': 'file://' + image}}],
                meta={'attachments': [doc], 'source_inbound_seq': 999, 'delivery_ids': ['must-not-leak']}),
        Message('e', 'assistant', 'here', source_task_id='task', tool_calls=[{'id': 'c1', 'name': 'reply', 'arguments': {}}]),
        Message('f', 'tool', 'done', name='reply', tool_call_id='c1', source_task_id='task',
                meta={'tool_result_attachments': [doc]}),
        Message('g', 'user', 'child result', meta={'child_session_id': child, 'child_task_id': 'task'}),
    ])
    result = src.client.get(src.url)
    assert result.status_code == 200, result.text[:200]
    assert '.clonoth' in result.headers['content-disposition']
    with ZipFile(io.BytesIO(result.content)) as z:
        assert len(z.namelist()) == 5
        text = b''.join(z.read(p) for p in z.namelist())
        for bad in (b'must-not-leak', b'private-channel', b'private-context-key', rel.encode()):
            assert bad not in text
    dest = tmp_path / 'dest'
    with instance(dest) as dst:
        response = _import(dst, result.content)
        assert response.status_code == 200, response.text
        report = response.json()
        new = report['session_id']
        assert new != sid and report['channel'] == 'web' and report['source_channel'] == 'discord'
        assert report['messages'] == 6 and report['children'] == 1 and report['attachments'] == 2
        assert report['title'] == '' and report['title_source'] == 'imported'
        assert not dst.st.tasks and not dst.st.approvals
        info = dst.st.sessions[new]
        assert info.approval_rules is None and not info.provider_override and not info.workspace
        assert info.conversation_key.startswith('web:conv-')
        rows = dst.store.load(new)
        assert rows[0].source_task_id == 'compact_summary'
        assert 'source_inbound_seq' not in rows[1].meta
        assert rows[2].tool_calls[0]['id'] == rows[3].tool_call_id
        assert rows[2].source_task_id == rows[3].source_task_id == rows[4].meta['child_task_id'] != 'task'
        assert all(row.meta['imported'] for row in rows)
        new_child = rows[4].meta['child_session_id']
        assert new_child != child and dst.store.load(new_child)[0].content == 'child history'
        doc_path, image_path = [a['path'] for a in rows[1].meta['attachments']]
        assert doc_path in rows[1].content[0]['text'] and 'file://' + image_path == rows[1].content[1]['image_url']['url']
        api = '/v1/sessions/' + new
        assert dst.client.get(api + '/file', params={'source': 'attachment', 'path': doc_path}).content == b'my document'
        assert (dest / image_path).read_bytes() == b'image bytes'
        history = dst.client.get(api + '/history').json()['messages']
        assert history[2]['attachments'][0]['path'] == doc_path and history[2]['imported']
        assert not info.entry_node_id
        nodes = dest / 'config/nodes'
        nodes.mkdir(parents=True, exist_ok=True)
        (nodes / 'chosen.yaml').write_text('id: chosen\ntype: ai\n')
        assert dst.client.post('/v1/sessions/import?entry_node_id=unknown', content=result.content).status_code == 422
        second = dst.client.post('/v1/sessions/import?entry_node_id=chosen', content=result.content).json()['session_id']
        assert dst.st.sessions[second].entry_node_id == 'chosen'
        assert second != new
        second_child, = dst.st.parent_children[second]
        assert dst.client.delete('/v1/sessions/' + second).is_success
        assert dst.client.get(api + '/export').is_success
    with instance(dest) as restored:
        assert second_child not in restored.st._session_store._registry
        assert not restored.store.load(second_child)
        assert restored.st.get_or_create_session(channel='web', conversation_key=info.conversation_key) == new
        children = restored.client.get(api + '/children').json()
        assert children[0]['session_id'] == new_child and children[0]['status'] == 'completed'
        assert len(restored.store.load(new)) == 5
        reply = restored.client.post('/v1/inbound', json={'conversation_key': info.conversation_key,
                                                         'entry_node_id': 'chosen', 'text': 'continue', 'channel': 'web'})
        assert reply.is_success and reply.json()['session_id'] == new, reply.text


@pytest.mark.parametrize('channel', ['onebot', 'web'])
def test_image_roundtrip_and_opt_out(source, channel):
    sid = source.st.get_or_create_session(channel=channel, conversation_key=f'{channel}:with-image')
    path = f'data/attachments/{sid}/image.png'
    target = source.root / path
    target.parent.mkdir(parents=True)
    target.write_bytes(base64.b64decode(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='))
    content = build_multimodal_content('photo', [{'path': path, 'type': 'image'}])
    source.store.append(sid, Message('photo', 'user', content))
    for include in (True, False):
        response = source.client.get(f'/v1/sessions/{sid}/export', params={'attachments': include})
        assert response.status_code == 200
        result = _import(source, response.content).json()
        assert result['channel'] == 'web' and result['source_channel'] == channel
        assert result['session_id'] != sid and result['attachments'] == int(include)
        assert result['title'] == 'photo'
        msg, = source.store.load(result['session_id'])
        assert path not in str(msg.content)
        if include:
            copied = msg.meta['attachments'][0]['path']
            assert copied in msg.content[0]['text'] and (source.root / copied).read_bytes() == target.read_bytes()
            prepared, = prepare_messages_for_llm([msg.to_dict()], source.root)
            # The model adapter may re-encode PNG as JPEG; compare against the source conversion.
            original, = prepare_messages_for_llm([{'role': 'user', 'content': content}], source.root)
            url = prepared['content'][1]['image_url']['url']
            assert url.startswith('data:image/') and url == original['content'][1]['image_url']['url']
        else:
            assert 'file://' not in str(msg.content) and 'Attached images:' not in msg.content[0]['text']


def test_export_excludes_unrelated_restricted_and_missing_files(source):
    folder = source.root / 'data/attachments'
    (folder / 'read_file').mkdir(parents=True)
    for name in ('private.txt', 'unrelated.txt', 'read_file/internal.txt', 'blocked.txt'):
        (folder / name).write_bytes(b'must-not-leak')
    (folder / 'symlink.txt').symlink_to(folder / 'private.txt')
    source.store.append(source.sid, Message('a', 'user', 'data/attachments/unrelated.txt',
        meta={'attachments': ['data/attachments/' + p for p in ('symlink.txt', 'read_file/internal.txt', 'missing.txt', 'blocked.txt')]}))
    with patch.object(source.st.policy, 'evaluate_read_file', return_value=SimpleNamespace(safety_level=SafetyLevel.deny)):
        result = source.client.get(source.url)
    with ZipFile(io.BytesIO(result.content)) as z:
        assert len(z.namelist()) == 2
        assert json.loads(z.read('manifest.json'))['missing'] == 3
    report = _import(source, result.content).json()
    assert report['attachments'] == 0 and report['missing'] == 3


def test_transfer_slots_and_routes_follow_plugin_lifetime(source):
    def slots():
        plugins = source.client.get('/v1/plugins').json()['plugins']
        return {s['slot']: s['script'] for p in plugins if p['name'] == 'session_transfer' for s in p['web']['slots']}

    before = slots()
    assert set(before) == {'session_browser_actions', 'session_item_actions', 'session_browser_item_actions'}
    assert all('registerAction(' in script for script in before.values())
    assert before['session_item_actions'] == before['session_browser_item_actions']
    source.st.plugin_admin_unload('session_transfer')
    assert slots() == {} and source.client.get(source.url).status_code == 404
    source.st.plugin_admin_load('session_transfer')
    assert slots() == before and len(source.st.routes_face.list_routes('session_transfer')) == 2


def test_browser_download_grant(source):
    source.store.append(source.sid, Message('m', 'user', 'download'))
    path = '/v1/plugins/session_transfer/download'
    anonymous = {'Authorization': ''}
    client = source.client
    assert client.post(source.url, headers=anonymous).status_code == 401
    assert client.post(path, headers=anonymous, data={'ticket': 'invalid'}).status_code == 401
    assert client.post(path, headers=anonymous, data={'ticket': 'x' * 256}).status_code == 400
    issued = client.post(source.url)
    assert issued.status_code == 200 and issued.headers['cache-control'] == 'no-store'
    ticket = issued.json()
    assert len(ticket['ticket']) == 43
    assert client.post(path, headers=anonymous, json=ticket).status_code == 401
    assert client.post(path, headers={**anonymous, 'Origin': 'https://foreign.invalid'}, data=ticket).status_code == 403
    response = client.post(path, headers=anonymous, data=ticket)
    assert response.status_code == 200 and response.headers['content-type'] == 'application/zip'
    assert int(response.headers['content-length']) == len(response.content)
    assert response.headers['x-accel-buffering'] == 'no'
    assert _import(source, response.content).json()['messages'] == 1
    assert client.post(path, headers=anonymous, data=ticket).status_code == 401
    pending = client.post(source.url).json()
    assert client.post(source.url).status_code == 200
    assert client.post(source.url).status_code == 429
    source.st.plugin_admin_unload('session_transfer')
    assert path not in client.app.state.auth_exempt_paths
    source.st.plugin_admin_load('session_transfer')
    assert client.post(path, headers=anonymous, data=pending).status_code == 401


def test_browser_grant_expiration(source):
    source.store.append(source.sid, Message('m', 'user', 'download'))
    path = '/v1/plugins/session_transfer/download'
    for auth, delay in ((None, 31), (SimpleNamespace(available=True, setup_completed=True,
            verify_jwt=lambda token: {'sub': 'test', 'exp': time.time() + 3}), 5)):
        with patch.object(admin_api, '_web_auth', auth):
            ticket = source.client.post(source.url).json()
        assert 'ticket' in ticket
        with patch('engine.builtin.session_transfer.time', wraps=time) as clock:
            clock.monotonic.return_value = time.monotonic() + delay
            assert source.client.post(path, data=ticket, headers={'Authorization': ''}).status_code == 401


def test_busy_filters_and_auth(source):
    st, sid = source.st, source.sid
    source.store.append(sid, Message('a', 'user', 'hello'))
    st._session_store.on_child_session_created('child_1', sid, 'agent', 'old')
    st.parent_children[sid] = {'child_1'}
    assert source.client.get(source.url, headers={'Authorization': ''}).status_code == 401
    assert source.client.post('/v1/sessions/import', content=b'', headers={'Authorization': ''}).status_code == 401
    with patch.object(st, '_task_referenced_session_ids_locked', return_value={sid}):
        assert source.client.get(source.url).status_code == 409
        assert source.client.post(source.url).status_code == 409
    archive_bytes = source.client.get(source.url + '?children=false&attachments=false').content
    assert _import(source, archive_bytes).json()['children'] == 0
    st.create_approval(session_id=sid, operation='test', details={})
    assert source.client.get(source.url).status_code == 409


def _pack(row, extra=None, **fields):
    out = io.BytesIO()
    session = dict(id='s', parent='', node='', status='completed', channel='onebot', **fields)
    with ZipFile(out, 'w') as z:
        z.writestr('manifest.json', json.dumps({'version': 1, 'sessions': [session]}))
        rows = row if isinstance(row, list) else [row]
        z.writestr('history/0.jsonl', '\n'.join(map(json.dumps, rows)))
        if extra:
            z.writestr(extra, b'payload')
    return out.getvalue()


def test_legacy_import_uses_only_ordinary_user_text(source):
    rows = [dict(role='user', content='summary', message_type='summary'),
            dict(role='user', content='callback', meta={'child_session_id': 'child'}),
            dict(role='user', content='interrupt', meta={'preempt': True}),
            dict(role='user', content=[{'type': 'text', 'text': ''}, {'type': 'text', 'text': 'attachment'}]),
            dict(role='user', content='  第一行\n ' + '字' * 80),
            dict(role='user', content='ignored')]
    result = _import(source, _pack(rows, title_source='new', title_revision='999')).json()
    assert result['title'] == '第一行 ' + '字' * 46
    assert result['title_source'] == 'imported' and result['title_revision'] == '0'
    assert not source.st.tasks


def test_invalid_archive_no_residue(source, monkeypatch):
    link = ZipInfo('attachments/0.txt')
    link.external_attr = 0o120777 << 16
    user = {'role': 'user', 'content': 'ok'}
    bad = [b'bad zip', _pack(user, '../evil'), _pack(user, 'attachments/0.txt'), _pack(user, link),
           _pack(user, title=['bad']), _pack(user, title='a' * 121), _pack(user, title='bad\x00title'),
           _pack(dict(user, meta={'attachments': ['data/attachments/local.txt']})),
           _pack(dict(user, content=[{'type': 'image_url', 'image_url': {'url': 'file://data/attachments/local.png'}}])),
           _pack({'role': 'system', 'content': 'unsafe'}), _pack({'role': 'other', 'content': []})]
    for content in bad:
        assert _import(source, content).status_code == 400
    # Plugin reload replaces the package and its submodules. Patch the active instance.
    monkeypatch.setattr('engine.builtin.session_transfer.archive.MAX_BYTES', 64)
    assert _import(source, _pack(user)).status_code == 413
    assert not list((source.root / 'data/temp').glob('.transfer-*'))
    assert list(source.st.sessions) == [source.sid]


def test_failed_registry_write_rolls_back_files(source):
    from engine.builtin.session_transfer import archive
    row = {'role': 'user', 'content': 'hi', 'meta': {'attachments': ['attachments/0.txt']}}
    with patch.object(source.st._session_store, '_flush', side_effect=OSError('full')), pytest.raises(OSError):
        archive.import_bundle(source.st, io.BytesIO(_pack(row, 'attachments/0.txt')), source.root / 'data/temp')
    assert list(source.st._session_store._registry) == list(source.st.sessions) == [source.sid]
    assert not list((source.root / 'data/attachments').glob('*'))
    assert not list((source.root / 'data/conversations').glob('*.jsonl'))
