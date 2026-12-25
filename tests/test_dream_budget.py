"""Offline Dream scheduling, pagination and progress checks."""
from datetime import datetime, timedelta, timezone
import json
from threading import RLock
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx

import pytest
import yaml

from engine.builtin.dream import DreamHandler, _catalog, _read_progress
from engine.builtin.knowledge_inject import manage_memory
from engine.builtin.knowledge_inject.dream_router import DreamMemoryRouter
from engine.dream_budget import finish_batch, plan_dream_batch
from engine.protocol import TaskAction
from engine import runner
from engine.runner import _build_task_context
from providers.base import ProviderResponse, ToolCall
from toolbox.registry import ToolRegistry
from supervisor.state import SupervisorState
from test_engine_knowledge_migration import make_ctx, hook_ctx

NOW = datetime(2026, 12, 25, 3, tzinfo=timezone.utc)


def write_book(root, rows, folder='owner'):
    path = root / 'data/memory' / folder / 'notes.yaml'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({'entries': rows}, allow_unicode=True))
    return path


def item(i, **extra):
    return {'id': f'i{i}', 'source': 'auto', 'content': '记忆 🌙' * 13, 'keywords': ['topic'], **extra}


def plan(root, state=None, hits=None):
    return plan_dream_batch(_catalog(root), hits or {}, state or {}, NOW)


def done(batch):
    return finish_batch(batch, 'reviewed: ' + ','.join(str(i + 1) for i in range(len(batch['items']))),
                        {key: -1 for key, *_ in batch['items']})


def test_no_candidates_and_changed_version(tmp_path):
    protected = [item(1, source='manual'), item(2, source=''), item(3, constant=True),
                 item(4, enabled=False), item(5), item(5)]
    write_book(tmp_path, protected)
    assert plan(tmp_path) is None
    write_book(tmp_path, protected + [item(6)])
    batch = plan(tmp_path)
    assert len(batch['items']) == 1
    state = done(batch)
    assert plan(tmp_path, state) is None
    write_book(tmp_path, [item(6, content='changed')])
    assert plan(tmp_path, state)['items'] != batch['items']


def test_large_body_does_not_displace_other_items_and_can_resume(tmp_path):
    write_book(tmp_path, [item(0, content='文' * 320000, keywords=['x' * 150000]), item(1)])
    first = plan(tmp_path)
    (key, stamp, length), (other, *_) = first['items']
    assert length == 320000 and len(first['instruction'].encode()) < 1500
    state = finish_batch(first, 'reviewed: 1,2', {key: 3000, other: -1})
    assert stamp not in state['reviewed'] and state['pages'] == {stamp: 3000}
    second = plan(tmp_path, state)
    assert second['items'] == [first['items'][0]] and second['resume'] == {key: 3000}
    write_book(tmp_path, [item(0, content='new text')])
    assert not plan(tmp_path, state)['resume']


def test_unconfirmed_and_unread_items_are_not_checkpointed(tmp_path):
    write_book(tmp_path, [item(1), item(2), item(3)])
    batch = plan(tmp_path)
    (one, stamp, _), (two, *_), _ = batch['items']
    state = finish_batch(batch, '完成\nreviewed: 1,3', {one: -1, two: -1})
    assert state['reviewed'] == [stamp]
    assert len(plan(tmp_path, state)['items']) == 2
    assert not finish_batch(batch, 'no changes', {one: -1})['reviewed']


def test_large_groups_rotate_even_across_scopes(tmp_path):
    for folder in ['owner', 'owner/@work']:
        write_book(tmp_path, [item(i) for i in range(50)], folder)
    seen = set()
    state = {}
    entries = _catalog(tmp_path)
    for _ in range(8):
        batch = plan_dream_batch(entries, {}, state, NOW)
        assert len(batch['items']) <= 16 and len(batch['routes']) <= 32
        state = finish_batch(batch, '', {})
        seen.update((tuple(state['scope']), key) for key, *_ in batch['items'])
    assert len(seen) == 100


def test_scoped_expiry_and_promotion_reopen_review(tmp_path):
    write_book(tmp_path, [item(1, created_at=(NOW - timedelta(days=100)).isoformat(), content='x' * 400)])
    key = _catalog(tmp_path)[0]['_hit_key']
    state = done(plan(tmp_path))
    assert plan(tmp_path, state, hits={'i1': '2021-01-01'}) is None
    assert 'check_expiry' in plan(tmp_path, state, hits={key: '2021-01-01'})['instruction']
    assert 'check_skill' in plan(tmp_path, state, hits={key: NOW.isoformat()})['instruction']


@pytest.mark.asyncio
async def test_scheduler_to_live_page_and_back_to_lock(tmp_path):
    write_book(tmp_path, [item(0, content='a' * 3100)], 'owner/@project')
    cfg = tmp_path / 'config/runtime.yaml'
    cfg.parent.mkdir()
    cfg.write_text('memory:\n  dream:\n    enabled: true\n    cron: "* * * * *"\n    min_sessions: 99\n')
    lock = tmp_path / 'data/memory/.dream-lock'
    lock.write_text('{"last_run":"legacy"}')
    task = SimpleNamespace(task_id='t', status='running', result={})
    create = Mock(return_value=task)
    state = SimpleNamespace(tasks={'t': task})
    deferred = []
    schedule = dict(schedule_type='dream', workspace_root=tmp_path, now=NOW,
                    create_task=create, defer=deferred.append, acquire_lock=RLock(),
                    task_snapshots=lambda ids: SupervisorState._task_snapshots_from_hook_locked(state, ids))
    handler = DreamHandler()
    handler.on_tick(schedule)
    create.assert_not_called()
    deferred.pop()()
    create.assert_called_once()
    assert create.call_args.kwargs['node_id'] == 'system.dream'
    payload = create.call_args.kwargs['input_data']
    assert payload['use_context'] is False and '_memory_route' in payload
    assert 'extracted_signals' not in payload['instruction'] and 'a' * 101 not in payload['instruction']
    run = SimpleNamespace(task_context=_build_task_context(payload))
    args = dict(action='list', book='notes', id='i0')
    tc, _ = make_ctx(tmp_path, node_id='system.dream')
    async with tc.http:
        hook = hook_ctx('system.dream', 'manage_memory', args, tc)
        hook.rctx = run
        assert await DreamMemoryRouter().handle(hook) is None
        assert (await manage_memory(args, tc))['data']['next_offset'] == 3000
    action = TaskAction(action='finish', result={'text': 'defer'})
    await handler.on_task_end(SimpleNamespace(rctx=run, extra={'task_action': action}))
    task.result = action.to_dict()
    handler.on_tick(schedule)
    assert lock.read_text() == '{"last_run":"legacy"}'
    task.status = 'completed'
    handler.on_tick(schedule)
    checkpoint = _read_progress(tmp_path)
    assert checkpoint['note'] == 'defer' and list(checkpoint['pages'].values()) == [3000]
    assert 'a' * 40 not in lock.read_text()
    previous = lock.read_bytes()
    for status in ['failed', 'cancelled', 'missing']:
        handler = DreamHandler()
        handler.on_tick(schedule)
        deferred.pop()()
        assert create.call_args.kwargs['input_data']['task_context']['_dream_resume'] == {'notes/i0': 3000}
        task.status = status
        handler.on_tick(schedule)
        assert not handler._dream_pending and lock.read_bytes() == previous


@pytest.mark.asyncio
async def test_failed_request_does_not_acknowledge_pages_or_finish_task():
    run = SimpleNamespace(task_context={'_dream_run': True, '_dream_batch': True},
                          _dream_offsets={'notes/i0': 6000}, _dream_seen={'notes/i0': 3000})
    error = ProviderResponse(ok=False, error='payload too large', status_code=413)
    ctx = SimpleNamespace(rctx=run, response=error)
    assert await DreamHandler().after_llm_call(ctx) is None
    assert run._dream_seen == {'notes/i0': 3000}


@pytest.mark.asyncio
async def test_real_inference_loop_returns_paging_progress_without_chat_history(tmp_path):
    nodes = tmp_path / 'config/nodes'
    nodes.mkdir(parents=True)
    source = Path(__file__).resolve().parents[1] / 'engine/builtin/nodes/system.dream.yaml'
    (nodes / source.name).write_bytes(source.read_bytes())
    (nodes.parent / 'runtime.yaml').write_text('memory:\n  dream:\n    enabled: true\n    cron: "* * * * *"\n')
    write_book(tmp_path, [item(0, content='X' * 3000 + 'END OF BODY')])
    task = SimpleNamespace(task_id='t', status='running')
    create = Mock(return_value=task)
    handler = DreamHandler()
    ctx = dict(schedule_type='dream', now=NOW, workspace_root=tmp_path, create_task=create)
    handler.on_tick(ctx)
    request = create.call_args.kwargs
    calls = []

    class Provider:
        name = model = _api_key = 'offline'

        async def chat(self, *, messages, tools=None, **kwargs):
            calls.append(messages)
            if len(calls) < 3:
                args = dict(action='list', book='notes', id='i0', offset=(len(calls)-1)*3000)
                return ProviderResponse(ok=True, text='', usage={'prompt_tokens': 60000},
                                        tool_calls=[ToolCall(f'c{len(calls)}', 'manage_memory', args)])
            return ProviderResponse(ok=True, text='reviewed: 1', usage={'prompt_tokens': 2500})

        chat_stream = chat

    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={'ok': True, 'allowed': True}))
    with patch.object(runner, '_create_provider_from_registry', return_value=Provider()):
        async with httpx.AsyncClient(transport=transport) as http:
            task.result = await runner._run_node_task(
                http=http, llm_http=http, sup_url='http://sup.invalid', ws_root=tmp_path,
                registry=ToolRegistry(workspace_root=tmp_path, tools_dir=tmp_path/'tools'),
                task={'task_id': 't', 'node_id': request['node_id'], 'input': request['input_data']},
                worker_id='w', session_id='s', session_generation=1, api_key='offline',
                base_url='http://llm.invalid/v1', default_model='test')
    assert len(calls) == 3 and 'END OF BODY' not in str(calls[0])
    assert 'next_offset' in str(calls[1][-1]) and 'END OF BODY' in str(calls[2][-1])
    assert task.result['result']['progress'] == {'notes/i0': -1}
    assert not (tmp_path/'data/conversations/s.jsonl').exists()
    task.status = 'completed'
    state = SimpleNamespace(tasks={'t': task})
    handler.on_tick(dict(ctx, task_snapshots=lambda ids: SupervisorState._task_snapshots_from_hook_locked(state, ids)))
    assert plan(tmp_path, _read_progress(tmp_path)) is None


@pytest.mark.asyncio
async def test_partial_route_cannot_overwrite_or_delete_a_different_scope(tmp_path):
    folder = tmp_path / 'data/memory/owner'
    folder.mkdir(parents=True)
    path = folder / 'notes.yaml'
    before = 'book: notes\nentries:\n- {id: omitted, content: original}\n'
    path.write_text(before)
    route = {'notes': {'ns': 'owner', 'ws': ''}}
    async def call(action, mid):
        args = {'action': action, 'id': mid, 'book': 'notes', 'content': 'new', 'scope': 'node'}
        ctx, _ = make_ctx(tmp_path, node_id='system.dream')
        async with ctx.http:
            hook = hook_ctx('system.dream', 'manage_memory', args, ctx, route=route)
            hook.rctx.task_context['_dream_run'] = True
            response = await DreamMemoryRouter().handle(hook)
            if response and response.block:
                return False
            return (await manage_memory(args, ctx))['ok']
    for action in ('delete', 'upsert', 'list'):
        assert not await call(action, 'omitted')
    assert path.read_text() == before
    route['notes/omitted'] = {'ns': 'owner', 'ws': '@project'}
    assert not await call('delete', 'omitted')
    assert await call('upsert', 'omitted')
    assert path.read_text() == before and (folder / '@project/notes.yaml').is_file()
    assert await call('upsert', 'new_item')
