"""Offline integration checks for the actual model retry and fallback pipeline."""
import asyncio
import itertools
from unittest.mock import AsyncMock

import httpx
import pytest

from engine import runner
from engine.builtin import fallback_provider
from engine.hooks.types import HookResult
from engine.inference import ai_step
from engine.worker_capacity import ExecutionSlot
from providers.base import ProviderResponse
from test_fallback_stream_integration import Provider, state


def offline():
    return ProviderResponse(ok=False, error='no route', error_kind='connect_error')


def setup_step(monkeypatch, stream=False):
    ls = state(stream)
    ls.retry_max = 1
    ls.retry_initial_delay = 0
    ls.runtime_cfg = {'engine': {'network_recovery': {'initial_delay_sec': 0.1}}}
    r = ls.rctx
    r.execution_slot = ExecutionSlot(asyncio.BoundedSemaphore(1), asyncio.BoundedSemaphore(1))
    r.execution_id, r.worker_id, r.supervisor_url = 'claim', 'worker', 'http://sup.invalid'
    r.http = AsyncMock()
    r.http.post.return_value = httpx.Response(200, json={'ok': True})
    r.llm_http = None
    request_ids = itertools.count()
    r.begin_llm_request = lambda: str(next(request_ids))
    ls.provider.chat = ls.provider.chat_stream = AsyncMock(side_effect=[offline(), offline(), ProviderResponse(ok=True, text='ok')])
    monkeypatch.setattr(fallback_provider, '_load_config', lambda root: {})

    async def hooks(point, ctx):
        if point == 'after_llm_call':
            r.workspace_root = '.'
            try:
                return await fallback_provider.FallbackProviderHandler().handle(ctx) or HookResult()
            finally:
                r.workspace_root = None
        return HookResult()
    monkeypatch.setattr(ai_step.hook_registry, 'afire', hooks)
    return ls


def transitions(ls):
    return [c.args[1]['waiting'] for c in ls.rctx.emit_event.await_args_list if c.args[0] == 'llm_network_wait']


@pytest.mark.asyncio
@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('backup', ['success', 'auth', 'offline'])
async def test_fallback_precedes_wait_and_preserves_step(monkeypatch, stream, backup):
    ls = setup_step(monkeypatch, stream)
    await ls.rctx.execution_slot.acquire()
    responses = {'success': ProviderResponse(ok=True, text='backup'),
                 'auth': ProviderResponse(ok=False, status_code=401, error='bad key'), 'offline': offline()}
    alt = Provider(thinking='', response=responses[backup])
    alt.chat_stream = alt.chat
    monkeypatch.setattr(fallback_provider, '_create_fallback_provider', lambda **kw: alt)
    monkeypatch.setattr(fallback_provider, '_load_config', lambda root: {
        'fallbacks': [{'base_url': 'https://example.invalid', 'provider': 'openai', 'api_key': 'mock'}]})
    ctx, _ = await ai_step._request_model_step(ls, 7)
    assert ctx.response.ok == (backup != 'auth') and ctx.step == 7
    assert ctx.provider is (alt if backup == 'success' else ls.provider)
    assert len(alt.calls) == 1
    recovered = backup == 'offline'
    assert transitions(ls) == ([True, False] if recovered else [])
    assert ls.provider.chat.await_count == (3 if recovered else 2)
    assert ls.rctx.http.post.await_count == int(recovered)
    if recovered:
        assert ls.rctx.http.post.await_args.kwargs['json']['execution_id'] == 'claim'
    assert ls.rctx.execution_slot.held


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['disabled', 'expired', 'preempt', 'stop', 'cancel', 'lost_rpc', 'exhausted', 'limit'])
async def test_no_replay_without_permission(monkeypatch, case):
    ls = setup_step(monkeypatch)
    r, cfg = ls.rctx, ls.runtime_cfg['engine']['network_recovery']
    await r.execution_slot.acquire()
    if case == 'disabled':
        cfg['enabled'] = False
    elif case == 'expired':
        r.http.post.return_value = httpx.Response(200, json={'ok': False})
    elif case == 'preempt':
        r.check_preempted.return_value = {'preempted': True, 'message': 'change'}
    elif case == 'stop':
        r.check_preempted.return_value = {'preempted': True}
        monkeypatch.setattr(ai_step, '_persist_ctx', lambda state, step: 'saved')
    elif case == 'cancel':
        r.check_cancelled.return_value = True
    elif case == 'limit':
        await r.execution_slot.waiting.acquire()
    else:
        cfg.update(max_wait_sec=1, initial_delay_sec=5)
        if case == 'lost_rpc':
            r.http.post.side_effect = httpx.ConnectError('lost')
        else:
            ls.provider.chat.side_effect = [offline(), offline(), offline()]
        monkeypatch.setattr(asyncio, 'sleep', AsyncMock())
    result = await ai_step._request_model_step(ls, 0)
    assert ls.provider.chat.await_count == (3 if case == 'exhausted' else 2)
    if case in ('expired', 'cancel'):
        assert result.action == 'cancelled'
    elif case == 'preempt':
        assert result is None and ls.preempt_inject_info['message'] == 'change'
    elif case == 'stop':
        assert result.action == 'preempted' and result.context_ref == 'saved'
    else:
        assert not result[0].response.ok
    assert transitions(ls) == ([] if case == 'disabled' else [True, False])


@pytest.mark.asyncio
async def test_parked_claim_releases_capacity_and_cancels_while_queued(monkeypatch):
    ls = setup_step(monkeypatch)
    slot = ls.rctx.execution_slot
    await slot.acquire()
    parked, resume = asyncio.Event(), asyncio.Event()

    async def delay(_):
        parked.set()
        await resume.wait()
    monkeypatch.setattr(asyncio, 'sleep', delay)
    task = asyncio.create_task(ai_step._request_model_step(ls, 1))
    await asyncio.wait_for(parked.wait(), 1)
    other = ExecutionSlot(slot.running, slot.waiting)
    await asyncio.wait_for(other.acquire(), 1)
    assert not await other.park(1) and other.held
    resume.set()
    loop = asyncio.get_running_loop()
    tick = asyncio.Event()
    loop.call_soon(tick.set)
    await tick.wait()
    assert not slot.held and not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    slot.release()
    assert slot.running.locked() and not slot.waiting.locked()
    other.release()
    assert not slot.running.locked() and transitions(ls) == [True, False]


@pytest.mark.asyncio
async def test_heartbeat_stops_only_on_explicit_rejection():
    http = AsyncMock()
    http.post.side_effect = [httpx.ConnectError('offline'), httpx.Response(200, json={'ok': False})]
    rejected = []
    await asyncio.wait_for(runner._heartbeat(http, 'http://sup.invalid', 't', 'w', interval=0,
                                            execution_id='claim', on_rejected=rejected.append), 1)
    assert rejected == ['t'] and http.post.await_count == 2
