"""Bounded approval state and versioned context statistics against isolated stores."""
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch

import pytest

from engine.conversation_store import ConversationStore, Message
from supervisor._helpers import _now
from supervisor.types import Approval, ApprovalStatus
from test_restart_supervisor import make_state
from test_web_history_pages import web


def test_approval_eviction_drops_old_ids_but_keeps_counts(web, monkeypatch):
    st = web.state
    monkeypatch.setattr(type(st), 'RECENT_APPROVAL_LIMIT', 2)
    keep = st.create_approval(session_id=web.sid, operation='tool_call', details={'name': 'test'})
    assert st.create_approval(session_id=web.sid, operation='tool_call', details=keep.details) is keep
    other = st.create_approval(session_id='other', operation='tool_call', details=keep.details)
    assert other.approval_id != keep.approval_id
    done = []
    for i, decision in enumerate(('deny', 'allow', 'allow')):
        item = st.create_approval(session_id=web.sid, operation='write_file', details={'i': i}, tool_call_id=str(i))
        done.append(st.decide_approval(approval_id=item.approval_id, decision=decision, comment='original'))
    assert set(st.approvals) == {keep.approval_id, other.approval_id}
    assert list(st.recent_approvals) == [a.approval_id for a in done[1:]]
    expected = {'pending': 2, 'denied': 1, 'allowed': 2}
    assert web.client.get('/v1/admin/state').json()['approvals'] == expected
    assert len(web.client.get(web.api + '/pending_approvals').json()) == 1
    url = '/v1/approvals/' + done[0].approval_id
    assert web.client.get(url).status_code == 404
    assert web.client.post(url, json={'decision': 'allow'}).status_code == 404
    recent = '/v1/approvals/' + done[1].approval_id
    assert web.client.get(recent).json() == done[1].model_dump(mode='json')
    assert web.client.post(recent, json={'decision': 'deny'}).json()['decision'] == 'allow'
    assert web.client.get('/v1/approvals/missing').status_code == 404
    assert st.admin_state().approvals == expected
    assert len([e for e in st.eventlog.events if e['type'] == 'approval_decided']) == 3
    assert not (web.root / 'data' / 'approvals').exists()
    st.restart_recovery.begin()
    st.restart_recovery.finalize()
    plan = json.loads(st.restart_recovery.path.read_text())
    assert set(plan['approvals']) == set(st.approvals) | set(st.recent_approvals)
    restored = make_state(web.root, 'second')
    assert restored.admin_state().approvals == expected
    assert restored.get_approval(done[0].approval_id) is None
    assert restored.get_approval(keep.approval_id) == keep
    assert list(restored.recent_approvals.values()) == done[1:]
    cold = make_state(web.root, 'ordinary')
    assert not cold.approvals and not cold.recent_approvals
    assert sum(cold.admin_state().approvals.values()) == 0


def test_old_handoff_import_retains_last_thousand_by_decision_time(tmp_path):
    st = make_state(tmp_path, 'old')
    st.restart_recovery.begin()
    st.restart_recovery.finalize()
    path = st.restart_recovery.path
    data = json.loads(path.read_text())
    data.pop('approval_counts')  # Legacy plans only included a dictionary of approvals.
    now = _now()
    for i in reversed(range(1003)):
        item = Approval(approval_id=str(i), operation='test', session_id='s', fingerprint=str(i),
                        requested_at=now, status='allowed', decision='allow', decided_at=now + timedelta(seconds=i))
        data['approvals'][str(i)] = item.model_dump(mode='json')
    for run in ('new', 'retry'):
        path.write_text(json.dumps(data))
        current = make_state(tmp_path, run)
        assert not current.approvals
        assert current.admin_state().approvals == {'pending': 0, 'allowed': 1003, 'denied': 0}
        assert list(current.recent_approvals) == list(map(str, range(3, 1003)))
        assert current.get_approval('0') is None


def test_approval_write_failure_and_racing_decisions(tmp_path):
    st = make_state(tmp_path, 'race')
    item = st.create_approval(session_id='s', operation='write_file', details={})
    def decide(value):
        return st.decide_approval(approval_id=item.approval_id, decision=value)
    with patch.object(st.eventlog, 'append', side_effect=OSError('disk full')), pytest.raises(OSError):
        decide('allow')
    assert st.get_approval(item.approval_id).status == ApprovalStatus.pending
    assert not st.recent_approvals
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(decide, ['deny', 'allow'] * 8))
    assert all(item == results[0] for item in results)
    assert sum(st.admin_state().approvals.values()) == 1
    assert not st.approvals
    st.rebuild_from_events(list(st.eventlog.events))
    assert sum(st.admin_state().approvals.values()) == 1
    assert not st.approvals


def test_context_stats_append_replace_clear_and_live_usage(web):
    def read():
        response = web.client.get(web.api + '/context_window')
        assert response.status_code == 200
        return response.json()

    sid, store = web.sid, web.store
    store.append_batch(sid, [Message('1', 'user', [{'text': 'ab'}, {'image_url': 'abc'}]),
                             Message('2', 'assistant', 'cd', meta={'usage': {'prompt_tokens': 35,
                                     'completion_tokens': 7, 'cached_prompt_tokens': 12}})])
    size = store.history_files([sid])[0][1][1]
    with patch.object(ConversationStore, 'load', side_effect=AssertionError('full load')), \
            patch.object(ConversationStore, 'history_records', wraps=ConversationStore.history_records) as scan:
        first = read()
        assert first['message_count'] == 2 and first['estimated_tokens'] == 1
        assert first['prompt_tokens'] == 35 and first['usage']['cached_prompt_tokens'] == 12
        assert read() == first and scan.call_count == 1
        store.append(sid, Message('3', 'assistant', 'ef', meta={'usage': {'_compacted_stale': True, 'prompt_tokens': 99}}))
        second = read()
        assert scan.call_args.kwargs['start'] == size and scan.call_count == 2
        assert second['message_count'] == 3 and second['estimated_tokens'] == 2 and second['prompt_tokens'] == 35
        store.replace_all(sid, [Message('4', 'user', 'new')])
        fresh = read()
        assert scan.call_args.kwargs['start'] == 0 and scan.call_count == 3
        assert fresh['message_count'] == 1 and fresh['source'] == 'estimate' and fresh['effective_tokens'] == 1
        branch, _ = web.state._create_entry_branch_locked(sid, 123)
        for key, node, tokens in [(branch, 'main', 40), (sid, 'system.summary', 101), ('other', 'other', 66)]:
            web.state.update_context_usage(key, {'node_id': node, 'usage': {'prompt_tokens': tokens}})
        with patch.object(web.state, '_is_switchable_entry_node', return_value=True) as check:
            assert read()['effective_tokens'] == 40
            check.assert_called_once_with('main')
        web.state._purge_context_usage_for_session(branch)
        store.delete(sid)
        assert read()['message_count'] == 0
        assert scan.call_count == 3


def test_retry_discards_live_usage_from_rolled_back_turn(web):
    web.store.append_batch(web.sid, [
        Message('first', 'user', 'hello'),
        Message('answer', 'assistant', 'ok', meta={'usage': {'prompt_tokens': 14}}),
        Message('retry', 'user', 'second'),
        Message('removed', 'assistant', 'no', meta={'usage': {'prompt_tokens': 55}}),
    ])
    web.state.update_context_usage(web.sid, {'node_id': 'main', 'usage': {'prompt_tokens': 60}})
    endpoint = web.api + '/context_window'
    with patch.object(web.state, '_is_switchable_entry_node', return_value=True):
        assert web.client.get(endpoint).json()['effective_tokens'] == 60
        assert web.client.post(web.api + '/retry', json={'message_id': 'retry'}).status_code == 422
        assert len(web.store.load(web.sid)) == 4
        nodes = web.root / 'config/nodes'
        nodes.mkdir(parents=True, exist_ok=True)
        (nodes / 'main.yaml').write_text('id: main\ntype: ai\n')
        assert web.client.post(web.api + '/switch_node', json={'target_node_id': 'main'}).is_success
        retry = web.client.post(web.api + '/retry', json={'message_id': 'retry'})
        assert retry.json()['truncated_messages'] == 2
        assert web.client.get(endpoint).json()['effective_tokens'] == 14


def test_context_concurrent_read_and_replace_during_scan(web):
    sid = web.sid
    web.store.append(sid, Message('1', 'user', 'old'))
    read = ConversationStore.history_records
    starts = []
    def replace(path, size, *, start):
        starts.append(start)
        yield from read(path, size, start=start)
        if len(starts) == 1:
            web.store.replace_all(sid, [Message('2', 'user', 'replacement')])
    with patch.object(ConversationStore, 'history_records', replace), ThreadPoolExecutor(6) as pool:
        results = list(pool.map(web.state.get_session_context_usage, [sid] * 12))
    assert starts == [0, 0]
    assert all(data['estimated_tokens'] == 3 and data['message_count'] == 1 for data in results)


def test_context_scan_does_not_block_health(web):
    started, release = threading.Event(), threading.Event()
    web.store.append(web.sid, Message('1', 'user', 'hello'))
    def slow(*args, **kwargs):
        started.set()
        assert release.wait(3), 'blocked the event loop'
        return []
    with patch.object(ConversationStore, 'history_records', slow), ThreadPoolExecutor(1) as pool:
        response = pool.submit(web.client.get, web.api + '/context_window')
        try:
            assert started.wait(2)
            assert web.client.get('/v1/health').status_code == 200
        finally:
            release.set()
        assert response.result().status_code == 200
