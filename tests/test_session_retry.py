"""Exercise the session_actions retry route with real stores, no running engine."""
from unittest.mock import patch

import pytest

from engine.conversation_store import ConversationStore, Message
from test_web_history_pages import web


@pytest.fixture
def chat(web):
    nodes = web.root / 'config/nodes'
    nodes.mkdir(parents=True, exist_ok=True)
    (nodes / 'main.yaml').write_text('id: main\ntype: ai\n')
    web.state.switch_session_node(web.sid, 'main')
    return web


def retry(chat, **body):
    response = chat.client.post(chat.api + '/retry', json=body)
    assert response.is_success, response.text
    result = response.json()
    seq = result['new_inbound_seq']
    event = chat.state._inbound_events[seq]
    assert event['session_id'] == chat.sid
    task, = [task for task in chat.state.tasks.values() if task.source_inbound_seq == seq]
    return result, event['payload'], task


def test_message_id_resolves_options_but_not_old_configuration(chat):
    chat.store.append_batch(chat.sid, [Message('first', 'user', 'keep'),
        Message('uuid', 'user', 'question', meta={'source_inbound_seq': 101}),
        Message('answer', 'assistant', 'old answer')])
    original = {'text': 'question', 'channel': 'obsolete', 'conversation_key': 'obsolete',
                'message_id': 'platform-id', 'use_branch': True, 'use_context': False,
                'entry_node_id': 'retired', 'provider_override': {'model': 'old'},
                'approval_rules': {'old': True}, 'request_id': 'old-request'}
    chat.state._inbound_events[101] = {'session_id': chat.sid, 'payload': original}
    result, payload, task = retry(chat, message_id='uuid', new_text='edited')
    assert result['source_inbound_seq'] == 101 and result['truncated_messages'] == 2
    assert payload == {'text': 'edited', 'channel': 'web', 'conversation_key': 'web:page',
                       'message_id': 'platform-id', 'entry_node_id': 'main', 'use_branch': True,
                       'use_context': False, '_retry_of': 101}
    assert task.node_id == 'main' and task.session_id == f"branch_{result['new_inbound_seq']}"
    assert task.input['instruction'] == 'edited' and not task.input['use_context']
    assert task.input['task_context']['message_id'] == 'platform-id'
    assert [m.id for m in chat.store.load(chat.sid)] == ['first']
    assert original['text'] == 'question'


@pytest.mark.parametrize('cache', ['pruned', 'missing', 'empty'])
def test_pruned_or_missing_payload_rebuilds_serial_web_input(chat, cache):
    if cache != 'missing':
        chat.state._inbound_events[102] = {'session_id': chat.sid}
        if cache == 'empty':
            chat.state._inbound_events[102]['payload'] = {}
    attachments = [{'path': 'data/attachments/demo.txt', 'type': 'file'}]
    chat.store.append(chat.sid, Message('uuid', 'user', [
        {'type': 'text', 'text': 'summarize'}, {'type': 'text', 'text': '[Attached file: demo.txt]\nbody'}],
        meta={'source_inbound_seq': 102, 'attachments': attachments}))
    _, payload, task = retry(chat, source_inbound_seq=102, message_id='message:page:user:inbound:102')
    assert payload['text'] == 'summarize' and payload['attachments'] == attachments
    assert payload['use_branch'] is False and task.session_id == chat.sid
    assert task.input['instruction'] == 'summarize' and task.input['attachments'] == attachments
    assert task.input['task_context']['conversation_key'] == 'web:page'
    assert payload['_retry_of'] == 102 and 'message_id' not in payload


@pytest.mark.parametrize('channel, branched', [('discord_guild', True), ('discord_dm', False)])
def test_historical_channel_uses_current_session(chat, channel, branched):
    chat.sid = chat.state.get_or_create_session(channel=channel, conversation_key='discord:123', entry_node_id='main')
    chat.api = f'/v1/sessions/{chat.sid}'
    chat.store.append(chat.sid, Message('uuid', 'user', 'hello', meta={'source_inbound_seq': 103}))
    _, payload, task = retry(chat, message_id='uuid')
    assert payload['channel'] == channel and payload['conversation_key'] == 'discord:123'
    assert task.input['task_context']['channel'] == channel
    assert task.session_id.startswith('branch_') is branched


def test_memory_only_live_input_preserves_explicit_serial_mode(chat):
    chat.state._inbound_events[104] = {'session_id': chat.sid, 'payload': {
        'text': 'unpersisted', 'use_branch': False, 'use_context': False, 'message_id': 'incoming'}}
    result, payload, task = retry(chat, source_inbound_seq=104)
    assert result['truncated_messages'] == 0 and task.session_id == chat.sid
    assert payload['text'] == 'unpersisted' and not task.input['use_context']
    assert payload['message_id'] == 'incoming'


def test_attachment_only_retry_and_explicit_serial_option(chat):
    chat.sid = chat.state.get_or_create_session(channel='discord_guild', conversation_key='discord:321', entry_node_id='main')
    chat.api = f'/v1/sessions/{chat.sid}'
    attachments = [{'path': 'data/attachments/image.png', 'type': 'image'}]
    chat.store.append(chat.sid, Message('image', 'user', [
        {'type': 'text', 'text': '\n[Attached images: image.png]'},
        {'type': 'image_url', 'image_url': {'url': 'file://image.png'}}],
        meta={'source_inbound_seq': 109, 'attachments': attachments}))
    chat.state._inbound_events[109] = {'session_id': chat.sid, 'payload': {'use_branch': False}}
    _, payload, task = retry(chat, message_id='image', source_inbound_seq=109)
    assert payload['text'] == '' and task.input['attachments'] == attachments
    assert task.session_id == chat.sid and payload['use_branch'] is False


def test_branch_exclusive_message_is_not_injected_into_parent(chat):
    chat.store.append(chat.sid, Message('parent', 'user', 'keep'))
    branch, _ = chat.state._create_entry_branch_locked(chat.sid, 110)
    chat.store.append(branch, Message('child', 'user', 'not merged', meta={'source_inbound_seq': 110}))
    response = chat.client.post(chat.api + '/retry', json={'message_id': 'child'})
    assert response.status_code == 400
    assert [m.id for m in chat.store.load(chat.sid)] == ['parent']
    assert chat.store.load(branch)[-1].id == 'child' and not chat.state.tasks


def test_invalid_retry_does_not_cancel_or_truncate(chat):
    chat.store.append_batch(chat.sid, [Message('a', 'user', 'first', meta={'source_inbound_seq': 105}),
                                       Message('b', 'user', 'second', meta={'source_inbound_seq': 106})])
    chat.state._inbound_events[107] = {'session_id': 'other', 'payload': {'text': 'not part of this session'}}
    chat.state._inbound_events[108] = {'session_id': chat.sid}
    with patch.object(chat.state, 'cancel_active_tasks') as cancel:
        for body in ({'message_id': 'b', 'source_inbound_seq': 105}, {'source_inbound_seq': 107},
                     {'source_inbound_seq': 108}, {'message_id': 'a', 'new_text': '  '},
                     {'source_inbound_seq': 105.9}, {'message_id': 'b', 'source_inbound_seq': 'invalid'}):
            response = chat.client.post(chat.api + '/retry', json=body)
            assert 400 <= response.status_code < 500, response.text
        cancel.assert_not_called()
    assert [msg.id for msg in chat.store.load(chat.sid)] == ['a', 'b']
    assert not chat.state.tasks


def test_retry_rejects_branch_changes_before_cancelling(chat):
    chat.store.append(chat.sid, Message('retry', 'user', 'question'))
    branch, _ = chat.state._create_entry_branch_locked(chat.sid, 117)

    def append_to_branch(node):
        chat.store.append(branch, Message('late', 'assistant', 'concurrent result'))
        return node

    with patch.object(chat.state, 'validate_entry_node', side_effect=append_to_branch), \
            patch.object(chat.state, 'cancel_active_tasks') as cancel:
        response = chat.client.post(chat.api + '/retry', json={'message_id': 'retry'})
        cancel.assert_not_called()
    assert response.status_code == 409
    assert chat.store.load(branch)[-1].id == 'late' and not chat.state.tasks


def test_retry_rejects_external_append_during_final_read(chat, monkeypatch):
    chat.store.append_batch(chat.sid, [Message('keep', 'user', 'first'), Message('retry', 'user', 'second')])
    load = ConversationStore.load
    reads = 0

    def append_after_read(store, sid):
        nonlocal reads
        rows = load(store, sid)
        reads += 1
        if reads == 2:
            chat.store.append(sid, Message('new', 'user', 'concurrent input'))
        return rows

    monkeypatch.setattr(ConversationStore, 'load', append_after_read)
    response = chat.client.post(chat.api + '/retry', json={'message_id': 'retry'})
    assert response.status_code == 409
    assert [row.id for row in chat.store.load(chat.sid)] == ['keep', 'retry', 'new']
    assert not chat.state.tasks


def test_retry_accepts_cancellation_rows_and_commits_under_lock(chat, monkeypatch):
    st = chat.state
    chat.store.append_batch(chat.sid, [Message('keep', 'user', 'first'), Message('retry', 'user', 'second')])
    branch, _ = st._create_entry_branch_locked(chat.sid, 118)
    replace = ConversationStore.replace_all
    record = st.record_inbound_message_event

    def cancel(sid):
        chat.store.append(sid, Message('stop', 'system', 'cancelled', message_type='cancelled'))

    def checked_replace(store, sid, rows):
        assert st._lock._is_owned()
        replace(store, sid, rows)

    def checked_record(evt):
        assert st._lock._is_owned()
        record(evt)

    monkeypatch.setattr(st, 'cancel_active_tasks', cancel)
    monkeypatch.setattr(ConversationStore, 'replace_all', checked_replace)
    monkeypatch.setattr(st, 'record_inbound_message_event', checked_record)
    result, _, _ = retry(chat, message_id='retry')
    assert result['truncated_messages'] == 2
    assert [row.id for row in chat.store.load(chat.sid)] == ['keep']
    assert not chat.store.load(branch) and branch not in st._session_store._registry
    assert branch not in st._entry_branch_ids_for_parent_locked(chat.sid)


def test_retry_aborts_before_truncation_on_branch_cleanup_error(chat):
    chat.store.append(chat.sid, Message('retry', 'user', 'question'))
    branch, _ = chat.state._create_entry_branch_locked(chat.sid, 119)
    with patch.object(ConversationStore, 'delete', side_effect=PermissionError('read only')):
        response = chat.client.post(chat.api + '/retry', json={'message_id': 'retry'})
    assert response.status_code == 500 and '分支' in response.json()['detail']
    assert [row.id for row in chat.store.load(chat.sid)] == ['retry']
    assert chat.store.load(branch) and not chat.state.tasks
