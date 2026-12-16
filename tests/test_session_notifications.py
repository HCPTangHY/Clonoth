"""Notification contract tests using real routing, isolated stores and no LLM."""
import copy
import json
from unittest.mock import patch

import pytest

from supervisor import notifications
from supervisor.session_store import SessionStore
from test_goal_integration import case, claim, control, finish, reviewer, start, verdict


def alerts(c):
    return [e['payload']['cause'] for e in c.state.eventlog.events if e['type'] == 'session_notification']


def test_same_session_ordinary_reply_and_goal_acceptance(case):
    c = case
    task = start(c)
    claim(c, task)
    finish(c, task)
    assert not alerts(c)
    review = reviewer(c)
    finish(c, review, verdict(False), evidence=False)
    c.service.tick()
    next_task = c.service.documents[c.sid]['_roots'][-1]
    claim(c, next_task)
    finish(c, next_task)
    assert not alerts(c)
    c.state.append_outbound_message(session_id=c.sid, action_type='finish', text='ordinary answer')
    assert alerts(c) == ['finish']
    finish(c, reviewer(c), verdict(True), evidence=False)
    c.service.tick()
    c.service._save(copy.deepcopy(c.service.documents[c.sid]))
    assert alerts(c) == ['finish', 'goal_completed']


def test_goal_intervention_and_manual_pause(case):
    c = case
    task = start(c)
    claim(c, task)
    finish(c, task)
    needs_input = {**json.loads(verdict(False)), 'needs_user': True}
    finish(c, reviewer(c), json.dumps(needs_input), evidence=False)
    c.service.tick()
    assert alerts(c) == ['goal_needs_user']
    control(c, 'pause')
    assert alerts(c) == ['goal_needs_user']


def test_approval_counts_survive_reads_until_decision(case):
    c = case
    branch, _ = c.state._create_entry_branch_locked(c.sid, 987)
    approvals = [c.state.create_approval(session_id=sid, operation='write_file', details={'n': n})
                 for n, sid in enumerate((branch, c.sid))]
    seq = c.state.append_outbound_message(session_id=c.sid, action_type='ask', text='input?')['event_seq']
    assert notifications.mark_read(c.state, c.sid, 'one', seq)['pending_approvals'] == 2
    for left, approval in zip((1, 0), approvals):
        c.state.decide_approval(approval_id=approval.approval_id, decision='deny')
        assert notifications.snapshot(c.state, c.sid, 'one')['pending_approvals'] == left
    assert alerts(c) == ['approval', 'approval', 'ask', 'read', 'decided', 'decided']


def test_ignored_events_and_attachments(case):
    c = case
    other = c.state.get_or_create_session(channel='discord', conversation_key='discord:test')
    c.state.append_outbound_message(session_id=other, text='not web', action_type='finish')
    c.state.append_outbound_message(session_id=c.sid, text='command', action_type='reply')
    notifications.record(c.state, {'type': 'outbound_message', 'payload': {'action_type': 'finish', 'text': ' '}})
    assert not alerts(c)
    c.state.append_outbound_message(session_id=c.sid, action_type='finish', attachments=[{'name': 'file'}])
    assert alerts(c) == ['finish']


def test_persistence_stale_reads_and_write_failure(case):
    c = case
    first, second = [c.state.append_outbound_message(session_id=c.sid, text='private', action_type=kind)['event_seq']
                     for kind in ('finish', 'fail')]
    for stale in (first, second + 1):
        assert notifications.mark_read(c.state, c.sid, 'user:a', stale)['last_read_seq'] == 0
    with patch.object(c.state._session_store, '_flush', side_effect=OSError('read-only')):
        with pytest.raises(OSError):
            notifications.mark_read(c.state, c.sid, 'user:a', second)
    assert notifications.snapshot(c.state, c.sid, 'user:a')['last_read_seq'] == 0
    for _ in range(2):
        notifications.mark_read(c.state, c.sid, 'user:a', second)
    assert alerts(c) == ['finish', 'fail', 'read']
    store = SessionStore(c.root / 'data' / 'sessions.json')
    store.load()
    c.state._session_store = store
    assert notifications.snapshot(c.state, c.sid, 'user:a')['last_read_seq'] == second
    assert notifications.snapshot(c.state, c.sid, 'user:b')['last_read_seq'] == 0
    assert 'private' not in json.dumps(store._registry[c.sid]['notification'])
    store.on_session_reset(c.sid)
    assert notifications.snapshot(c.state, c.sid, 'user:a') is None
