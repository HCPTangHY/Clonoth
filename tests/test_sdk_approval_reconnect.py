"""Offline reconnect tests. No real approval or Discord call is made."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

import pytest

from clonoth_sdk.client import ClonothClient
from clonoth_sdk.config import BotConfig
from clonoth_sdk.event_router import EventRouter
from clonoth_sdk.state import SessionState, TriggerInfo
from clonoth_sdk.types import Event


def request(aid, sid='branch', operation='execute_command'):
    return dict(approval_id=aid, session_id=sid, status='pending', operation=operation,
                trust_level='external', details={}, source_inbound_seq=1 if sid == 'branch' else 0)


def event(seq, payload, kind='approval_requested'):
    return Event.from_dict(dict(seq=seq, type=kind, session_id=payload['session_id'], payload=payload))


def router_for(client):
    state = SessionState()
    state.register_session('discord:42', 'branch')
    state.register_session('web:1', 'other')
    state.register_trigger(TriggerInfo(1, 'discord:42', 'branch', False))
    router = EventRouter(client, state, SimpleNamespace(show_approval_ui=AsyncMock()),
                         BotConfig('http://offline.invalid', conversation_key_prefix='discord'))
    router._running = True
    return router


@pytest.mark.asyncio
async def test_restart_disconnect_and_failed_catchup_preserve_cursor_and_deduplicate():
    approvals = [request('one'), request('two'), request('three')]
    calls = []

    class Restart(ConnectionError):
        rcvd = SimpleNamespace(code=1012)

    class Client:
        async def ws_connect(self, last_seq, on_connected):
            calls.append(last_seq)
            if len(calls) == 1:
                raise ConnectionError('not yet ready')
            await on_connected()
            if len(calls) == 2:
                raise Restart()
            yield dict(seq=13, session_id='branch', type='approval_requested', payload=approvals[-1])
            yield dict(seq=14, type='custom')
            router.stop()

        async def poll_events(self, after_seq):
            assert after_seq == 10
            if len(calls) == 3:
                raise ConnectionError('HTTP temporarily unavailable')
            return [] if len(calls) == 2 else [event(i, row) for i, row in enumerate(approvals, 11)]

    router = router_for(Client())
    router._seq_initialized, router._after_seq = True, 10
    with patch('clonoth_sdk.event_router.asyncio.sleep', new_callable=AsyncMock) as wait:
        await router.run()
    assert calls == [10, 10, 10, 10] and router.after_seq == 14
    assert wait.await_args_list == [call(2.0), call(2.0), call(4.0)]
    assert [c.args[0] for c in router._cb.show_approval_ui.await_args_list] == ['one', 'two', 'three']


@pytest.mark.asyncio
async def test_snapshot_restores_evicted_owned_requests_only_and_skips_decided():
    current = [request('evicted'), request('overlap'), request('foreign', 'other'), request('unknown', 'unknown')]
    client = SimpleNamespace(poll_events=AsyncMock(return_value=[event(2501, request('old')),
                              event(2502, request('overlap'))]), pending_approvals=AsyncMock(return_value=current))
    router = router_for(client)
    router._seq_initialized, router._after_seq = True, 10
    await router._on_ws_connected()
    await router._on_ws_connected()
    assert router.after_seq == 2502
    assert [c.args[0] for c in router._cb.show_approval_ui.await_args_list] == ['overlap', 'evicted']
    assert not router._approval.is_handled('foreign')


@pytest.mark.asyncio
async def test_first_trigger_and_failed_delivery_can_recover_without_duplicate_ui():
    item = request('manual', operation='restart')
    client = SimpleNamespace(poll_events=AsyncMock(side_effect=[[event(1, item)], [event(1, item)], [], []]),
                             pending_approvals=AsyncMock(return_value=[item]))
    router = router_for(client)
    router._cb.show_approval_ui.side_effect = [RuntimeError('channel unavailable'), None]
    await router._on_ws_connected()
    assert client.poll_events.await_args_list[1] == call(after_seq=0)
    assert not router._approval.is_handled('manual')
    await router._on_ws_connected()
    await router._on_ws_connected()
    assert router._cb.show_approval_ui.await_count == 2 and router._approval.is_handled('manual')


@pytest.mark.asyncio
async def test_no_admin_credentials_or_snapshot_does_not_replay_decided_approvals():
    client = ClonothClient('http://offline.invalid')
    assert await client.pending_approvals() is None
    client.poll_events = AsyncMock(return_value=[event(2, request('closed')),
        event(3, request('closed'), 'approval_decided'), event(4, request('open'))])
    router = router_for(client)
    router._seq_initialized = True
    await router._on_ws_connected()
    assert router.after_seq == 4
    assert [c.args[0] for c in router._cb.show_approval_ui.await_args_list] == ['open']
