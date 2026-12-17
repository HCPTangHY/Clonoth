"""Regression tests for an execution host resuming after a long pause."""
import itertools
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from supervisor.main import _LeaseWatch
from supervisor.types import ApprovalStatus, Task, TaskKind, TaskStatus
from test_web_history_pages import web


@pytest.fixture
def expired(web, monkeypatch):
    web.now = datetime.now(timezone.utc)
    old = web.now - timedelta(hours=8)
    web.task = Task(task_id='work', session_id=web.sid, kind=TaskKind.node,
                    status=TaskStatus.running, worker_id='worker', execution_id='run',
                    created_at=old, updated_at=old, lease_expires_at=old + timedelta(seconds=120))
    web.state.tasks['work'] = web.task
    web.watch = _LeaseWatch()
    monkeypatch.setattr(web.state, '_route_completed_task_locked', Mock())
    return web


def sweep(web, seconds):
    with web.state._lock:
        web.watch.sweep_locked(web.state, web.now + timedelta(seconds=seconds))


@pytest.mark.parametrize('order', itertools.permutations(('get', 'sweep', 'renew')))
def test_wake_order(expired, order):
    for action in order:
        if action == 'get':
            tasks = expired.client.get(expired.api + '/running_tasks').json()['tasks']
            assert [t['task_id'] for t in tasks] == ['work']
        elif action == 'sweep':
            sweep(expired, 0)
        else:
            assert expired.state.renew_lease('work', 'worker', execution_id='run')
    sweep(expired, 60)
    assert expired.task.status == TaskStatus.running
    expired.state._route_completed_task_locked.assert_not_called()


def test_repeated_pause_and_replaced_claim(expired):
    for second in (0, 60, 900, 960):
        sweep(expired, second)
    assert expired.task.status == TaskStatus.running
    expired.task.execution_id = 'new'
    assert not expired.state.renew_lease('work', 'worker', execution_id='run')
    for second in (1020, 1080):
        sweep(expired, second)
        assert expired.task.status == TaskStatus.running
    sweep(expired, 1140)
    sweep(expired, 1200)
    assert expired.task.status == TaskStatus.failed
    expired.state._route_completed_task_locked.assert_called_once_with(expired.task)


def test_network_phase_is_scoped_to_claim_and_does_not_count_as_progress(expired):
    task = expired.task
    payload = {'task_id': 'work', 'execution_id': 'run', 'waiting': True}

    def phase():
        response = expired.client.post(expired.api + '/events', json={'type': 'llm_network_wait', 'payload': payload})
        assert response.is_success
        return expired.client.get(expired.api + '/running_tasks').json()['tasks'][0]['current_phase']

    assert phase() == 'network_wait'
    assert task.last_activity_at is None
    runtime = expired.state.execution_runtime
    assert 'network_wait' in runtime.execution_activity(['work'])['wait_reasons']
    payload.update(execution_id='old', waiting=False)
    assert phase() == 'network_wait'
    payload['execution_id'] = 'run'
    assert phase() == ''
    assert task.status == TaskStatus.running


def test_approval_then_cancellation(expired):
    expired.state.approvals['a'] = SimpleNamespace(status=ApprovalStatus.pending, session_id=expired.sid)
    for second in (0, 60, 120):
        sweep(expired, second)
    expired.state.approvals.clear()
    sweep(expired, 180)
    assert expired.task.status == TaskStatus.running
    expired.task.cancel_requested = True
    sweep(expired, 240)
    assert expired.task.status == TaskStatus.cancelled
