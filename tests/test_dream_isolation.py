"""Dream uses one model run, not the persistent history of prior maintenance jobs."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from engine import runner
from engine.builtin.compact import _check_and_compact
from engine.conversation_store import ConversationStore, Message
from engine.inference.ai_step import _shadow_write
from engine.inference.loop_state import _persist_ctx
from engine.task_record import load_task_records
from test_dynamic_history_foundation import run_task


def _dream_input():
    return {
        '_system_task': True, 'use_context': False,
        'task_context': {'is_system_task': True, 'use_context': False, '_dream_run': True},
        'instruction': '[auto_dream]\n' + 'signal' * 10000,
        '_memory_route': {'notes/item': {'ns': 'main', 'ws': '@work'}},
    }


def test_dream_uses_full_instruction_without_reading_or_replacing_history(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / 'data/conversations')
    store.append('main', Message('old', 'user', 'previous Dream'))
    path = tmp_path / 'data/conversations/main.jsonl'
    before = path.read_bytes()
    data = _dream_input()
    with patch.object(ConversationStore, 'load', side_effect=AssertionError('unexpected read')):
        sent = run_task(tmp_path, monkeypatch, input_data=data)
    assert sent['instruction'] == data['instruction'] and sent['history'] == []
    rctx = sent['rctx']
    assert rctx.task_context['_memory_route'] == data['_memory_route']
    ls = SimpleNamespace(rctx=rctx, node=sent['node'])
    for kind, role in [('dynamic_context', 'user'), ('assistant', 'assistant'), ('tool_result', 'tool')]:
        _shadow_write(ls, {'role': role, 'content': 'private working data'}, kind)
    assert rctx.conversation_store is None
    assert path.read_bytes() == before
    with patch('clonoth_runtime.load_runtime_config', return_value={
        'engine': {'child_session': {'main_session_enabled': False}},
    }):
        assert _persist_ctx(ls, 2) == ''
    record, = load_task_records(tmp_path, 'main')
    assert record.action == 'finish' and record.task_id == 'T'
    assert not record.first_message_id and not record.last_message_id


def test_interrupted_dream_does_not_replay_mutations(tmp_path, monkeypatch):
    data = _dream_input()
    data['resume_data'] = {'type': 'restart_interrupted'}
    with patch.object(ConversationStore, 'load', side_effect=AssertionError('no Dream checkpoint')):
        assert run_task(tmp_path, monkeypatch, input_data=data) == {}


def test_non_system_task_still_persists_initial_input(tmp_path, monkeypatch):
    data = {'instruction': 'question', 'use_context': False, 'task_context': {'_dream_run': True}}
    sent = run_task(tmp_path, monkeypatch, input_data=data)
    assert not sent['rctx'].task_context.get('_dream_run')
    assert [m.content for m in sent['rctx'].conversation_store.load('main')] == ['question']


@pytest.mark.parametrize('system, use_context, expected', [(True, False, 0), (False, False, 1), (True, True, 1)])
def test_only_stateless_system_tasks_skip_auto_compaction(tmp_path, system, use_context, expected):
    context = runner._build_task_context({'_system_task': system, 'use_context': use_context,
                                         'task_context': {'use_context': use_context}})
    store = Mock()
    store.load.return_value = []
    ls = SimpleNamespace(
        rctx=SimpleNamespace(task_context=context, conversation_store=store, session_id='s',
                             workspace_root=tmp_path, task_id='task', emit_event=AsyncMock()),
        messages=[], node=SimpleNamespace(id='custom'), compacted=False, compact_threshold=1000,
        last_prompt_tokens=10000, compact_keep_recent=1,
    )
    assert asyncio.run(_check_and_compact(SimpleNamespace(step=1, extra={}), ls)) is None
    assert store.load.call_count == store.invalidate_cache.call_count == expected
