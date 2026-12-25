"""Dream maintenance pages operate on a single live, versioned source entry."""
from types import SimpleNamespace

import pytest
import yaml

from engine.builtin import knowledge_inject as knowledge
from engine.builtin.knowledge_inject.dream_router import DreamMemoryRouter
from engine.dream_budget import entry_version
from engine.inference.pseudo_tools import build_node_tool_specs
from engine.node import _node_from_dict
from engine.restart_recovery import current_context
from test_engine_knowledge_migration import hook_ctx, make_ctx


@pytest.fixture
def batch(tmp_path):
    book = tmp_path / 'data/memory/owner/@work/notes.yaml'
    book.parent.mkdir(parents=True)
    entry = dict(id='item', source='auto', content='汉🌙' * 3100, keywords=['long' * 10000])
    scope = {'ns': 'owner', 'ws': '@work'}
    routes = {'notes/item': {**scope, 'version': entry_version(entry)}, 'notes': scope, 'projects': scope}
    run = SimpleNamespace(task_context={'_dream_run': True, '_dream_batch': True, '_memory_route': routes})

    def save():
        book.write_text(yaml.safe_dump({'book': 'notes', 'entries': [entry,
                        {'id': 'other', 'source': 'auto', 'content': 'hidden'}]}, allow_unicode=True))

    async def call(action='list', **kwargs):
        args = {'action': action, 'id': 'item', 'book': 'notes', **kwargs}
        node_id = run.task_context.get('entry_node_id', 'system.dream')
        ctx, _ = make_ctx(tmp_path, node_id=node_id, workspace_name='unrelated')
        async with ctx.http:
            hook = hook_ctx(node_id, 'manage_memory', args, ctx)
            hook.rctx = run  # Per-call ToolContext; one RunContext across the batch.
            blocked = await DreamMemoryRouter().handle(hook)
            assert blocked is None
            return await knowledge.manage_memory(args, ctx)

    save()
    return SimpleNamespace(book=book, entry=entry, routes=routes, run=run, save=save, call=call)


@pytest.mark.asyncio
async def test_contiguous_pages_before_mutation(batch):
    assert not (await batch.call('delete'))['ok']
    first = (await batch.call())['data']
    assert first['has_more'] and first['next_offset'] == 3000
    assert first['entries'][0]['content'] == batch.entry['content'][:3000]
    assert 'keywords' not in first['result'] and 'hidden' not in first['result']
    for bad in ({'offset': 3100}, {'offset': True}, {'offset': -1}, {'limit': 0}, {'limit': 3001}):
        assert not (await batch.call(**bad))['ok']
    assert batch.run._dream_offsets == {'notes/item': 3000}
    assert not (await batch.call('upsert', content='partial'))['ok']
    second = (await batch.call(offset=3000, limit=2500))['data']
    last = (await batch.call(offset=second['next_offset']))['data']
    assert last['can_modify'] and not last['has_more'] and last['next_offset'] is None
    assert ''.join(page['entries'][0]['content'] for page in (first, second, last)) == batch.entry['content']
    assert batch.run._dream_offsets == {'notes/item': -1}
    assert (await batch.call('upsert', content='complete', scope='node'))['ok']
    assert yaml.safe_load(batch.book.read_text())['entries'][0]['content'] == 'complete'
    assert not (batch.book.parents[1] / 'notes.yaml').exists()
    assert not (await batch.call('delete'))['ok']  # Version was superseded by the write.


@pytest.mark.asyncio
async def test_read_and_delete_in_one_model_response_is_not_a_review(batch):
    batch.run._dream_seen = {}
    for offset in [0, 3000, 6000]:
        assert (await batch.call(offset=offset))['ok']
    assert not (await batch.call('delete'))['ok']
    batch.run._dream_seen = dict(batch.run._dream_offsets)
    assert (await batch.call('delete'))['ok']


@pytest.mark.asyncio
async def test_resume_is_not_permission_to_delete(batch):
    batch.run.task_context['_dream_resume'] = {'notes/item': 5000}
    end = (await batch.call(offset=5000))['data']
    assert not end['has_more'] and not end['can_modify']
    assert batch.run._dream_offsets == {'notes/item': -1}
    assert not (await batch.call('delete'))['ok']
    assert (await batch.call(offset=0))['ok']
    assert (await batch.call(offset=3000))['ok']
    assert (await batch.call(offset=6000))['data']['can_modify']
    assert (await batch.call('delete'))['ok']
    assert [e['id'] for e in yaml.safe_load(batch.book.read_text())['entries']] == ['other']


@pytest.mark.asyncio
async def test_routes_are_exact_and_standard_book_insert_keeps_workspace(batch):
    for args in ({'book': ''}, {'id': ''}, {'id': 'other'}, {'id': '../item'}, {'book': 'unknown'}):
        assert not (await batch.call(**args))['ok']
    assert not (await batch.call('upsert', id='other', content='forbidden'))['ok']
    assert not (await batch.call('upsert', book='unknown', content='forbidden'))['ok']
    assert (await batch.call('upsert', book='projects', id='new', content='allowed', scope='node'))['ok']
    assert (batch.book.parent / 'projects.yaml').exists()
    assert not (batch.book.parents[1] / 'projects.yaml').exists()
    batch.routes['projects'] = {'ns': 'owner', 'ws': ''}
    assert not (await batch.call('upsert', book='projects', id='lost', content='not allowed'))['ok']
    assert not (batch.book.parents[1] / 'projects.yaml').exists()
    batch.book.rename(batch.book.parents[1] / 'notes.yaml')
    assert not (await batch.call())['ok']
    assert not getattr(batch.run, '_dream_offsets', {})


@pytest.mark.parametrize('change', [{'constant': True}, {'source': 'manual'}, {'source': ''}])
@pytest.mark.asyncio
async def test_protected_records_are_not_eligible_even_if_routed(batch, change):
    batch.entry.update(change)
    batch.save()
    batch.routes['notes/item']['version'] = entry_version(batch.entry)
    before = batch.book.read_bytes()
    for action in ('list', 'delete', 'upsert'):
        assert not (await batch.call(action, content='wrong'))['ok']
    assert batch.book.read_bytes() == before
    assert not getattr(batch.run, '_dream_offsets', {})


@pytest.mark.asyncio
async def test_changed_version_before_read_and_change_while_awaiting_approval(batch, monkeypatch):
    batch.entry['content'] = 'changed'
    batch.save()
    assert not (await batch.call())['ok']
    batch.routes['notes/item']['version'] = entry_version(batch.entry)
    assert (await batch.call())['ok']

    async def concurrent_edit(*args, **kwargs):
        batch.entry['content'] = 'concurrent change'
        batch.save()
        return None, None

    monkeypatch.setattr(knowledge, 'request_guard', concurrent_edit)
    assert not (await batch.call('delete'))['ok']
    assert yaml.safe_load(batch.book.read_text())['entries'][0]['content'] == 'concurrent change'


@pytest.mark.asyncio
async def test_changed_mid_page_preserves_only_prior_offset(batch):
    assert (await batch.call())['ok']
    batch.entry['priority'] = 5
    batch.save()
    assert not (await batch.call(offset=3000))['ok']
    assert batch.run._dream_offsets == {'notes/item': 3000}


@pytest.mark.asyncio
async def test_normal_list_is_not_paginated(tmp_path, batch):
    ctx, _ = make_ctx(tmp_path, node_id='owner', workspace_name='work')
    async with ctx.http:
        result = await knowledge.manage_memory({'action': 'list', 'book': 'notes', 'id': 'item',
                                                 'offset': 3000, 'limit': 1}, ctx)
    assert result['data']['entries'][0]['content'] == batch.entry['content']
    assert 'next_offset' not in result['data']


@pytest.mark.asyncio
async def test_custom_node_is_a_maintainer_only_during_a_dream_batch(batch):
    batch.run.task_context['entry_node_id'] = 'custom.librarian'
    assert not (await batch.call('delete'))['ok']
    assert (await batch.call())['data']['next_offset'] == 3000
    assert not (await batch.call('upsert', content='partial'))['ok']
    assert not (await batch.call('upsert', id='other', content='outside'))['ok']
    assert not (await batch.call('upsert', id='new', constant=True, content='forbidden'))['ok']
    assert (await batch.call('upsert', id='new', scope='node', content='added'))['ok']
    new = yaml.safe_load(batch.book.read_text())['entries'][-1]
    assert new['id'] == 'new' and new['source'] == 'auto'
    batch.run.task_context.pop('_dream_batch')
    ordinary = await batch.call()
    assert ordinary['ok'] and ordinary['data']['entries'] == []
    assert 'next_offset' not in ordinary['data']


def test_paging_schema_does_not_leak_to_other_nodes(tmp_path):
    specs = [t for t in knowledge.PLUGIN_META['tools'] if t['name'] == 'manage_memory']
    registry = SimpleNamespace(list_specs=lambda: specs)
    for name, maintenance in [('system.dream', True), ('custom.librarian', True),
                              ('custom.librarian', False), ('system.memory_extractor', False),
                              ('system.dream', False)]:
        node = _node_from_dict(tmp_path, name, dict(id=name, type='ai', control_tools='none',
                               tool_access={'mode': 'allowlist', 'allow': ['manage_memory']}))
        token = current_context.set(SimpleNamespace(task_context={'_dream_run': maintenance,
                                                                 '_dream_batch': maintenance}))
        try:
            _, tools = build_node_tool_specs(registry=registry, node=node)
        finally:
            current_context.reset(token)
        props = tools[0]['function']['parameters']['properties']
        assert ('offset' in props and 'limit' in props) == maintenance
    assert 'offset' not in specs[0]['input_schema']['properties']
