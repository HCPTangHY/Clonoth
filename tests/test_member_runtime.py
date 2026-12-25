"""Durable, serialized member sessions without engines or external providers."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from engine.conversation_store import ConversationStore, Message
from supervisor.eventlog import EventLog
from supervisor.state import SupervisorState


def boot(root, run_id):
    with patch('supervisor.state.auto_discover_and_register', return_value={}), \
            patch('engine.hooks.loader.load_external_plugins', return_value=0):
        state = SupervisorState(workspace_root=root,
            eventlog=EventLog(root / 'data/events.jsonl', run_id=run_id), policy=SimpleNamespace())
    state._maybe_trigger_turn_summary_locked = lambda task: None
    return state


@pytest.fixture
def env(tmp_path):
    nodes = tmp_path / 'config/nodes'
    nodes.mkdir(parents=True)
    (nodes / 'main.yaml').write_text('id: main\ntype: ai\noutput_mode: hybrid\n')
    state = boot(tmp_path, 'boot')
    owner = state.get_or_create_session(channel='web', conversation_key='web:owner', entry_node_id='main')
    state.sessions[owner].workspace = {'name': 'work'}
    return state.execution_runtime, state, owner


def admit(state, item, preempt=False):
    tid = item['task_id']
    if preempt:
        pending = state.is_task_preempted(tid)
        ids, text = pending['delivery_ids'], pending['message']
    else:
        ids, text = item['input']['delivery_ids'], item['input']['instruction']
    mid = 'msg:' + ids[0]
    ConversationStore(state.workspace_root / 'data/conversations').append(item['session_id'],
        Message(id=mid, role='user', content=text, source_task_id=tid, meta={'delivery_ids': ids}))
    if preempt:
        state.consume_preempt_message(tid, text, 0, delivery_ids=ids, message_id=mid, execution_id=item['execution_id'])
    else:
        state.execution_runtime.admit(tid, ids, mid, item['execution_id'])


def complete(state, item, action='finish'):
    result = {'action': action, 'result': {'text': 'member output'}}
    if action == 'fail':
        result['error'] = 'member error'
    return state.complete_task(task_id=item['task_id'], worker_id='engine',
                               execution_id=item['execution_id'], result=result)


def test_session_binding_fork_and_restart(env, tmp_path):
    rt, state, owner = env
    store = ConversationStore(tmp_path / 'data/conversations')
    store.append(owner, Message(id='shared', role='user', content='shared'))
    a = rt.ensure_member_session(owner, 'main', 'A', fork_from=owner)
    sid = a['session_id']
    b = rt.ensure_member_session(owner, 'main', 'B')
    assert a['is_child'] and a['node_id'] == 'main' and a['workspace'] == {'name': 'work'}
    assert b['session_id'] != sid and not store.load(b['session_id'])
    assert state.sessions[sid].channel == 'internal'
    assert not state.tasks and sid in state.parent_children[owner]
    store.append(owner, Message(id='later', role='user', content='later'))
    rt = boot(tmp_path, 'restart').execution_runtime
    recovered = rt.ensure_member_session(owner, 'main', 'A', fork_from=owner)
    assert recovered['session_id'] == sid and recovered['workspace'] == a['workspace']
    assert [m.content for m in store.load(sid)] == ['shared']
    assert rt.ensure_member_session(sid, 'main', 'A')['session_id'] != sid
    with pytest.raises(ValueError, match='parent'):
        rt.ensure_member_session(sid, 'main', 'C', fork_from=owner)


@pytest.mark.parametrize('action', ['finish', 'ask', 'fail'])
def test_internal_output_after_routing(env, action):
    rt, state, owner = env
    sid = rt.ensure_member_session(owner, 'main', 'A')['session_id']
    events = []
    rt.subscribe(events.append)
    entry = rt.deliver_member(sid, 'work', 'agent:a', generation=1)
    assert entry['strategy'] == 'inbound' and not entry['deduped']
    rt.watch(entry['task_id'])
    item = state.assign_next_task(worker_id='engine')
    assert item['session_id'] == sid and not item['input']['branch_session_id']
    assert item['input']['inbound_message_type'] == 'agent_message'
    assert item['input']['delivery_ids'] == ['agent:a']
    admit(state, item)
    complete(state, item, action)
    output = [e['task'] for e in events if e.get('task', {}).get('status') in ('completed', 'failed')]
    assert len(output) == 1 and not output[0]['routing_pending']
    assert output[0]['result']['action'] == action
    assert not any(e['type'] == 'outbound_message' for e in state.eventlog.events)
    assert len(state.tasks) == 1 and state.assign_next_inbound(worker_id='adapter') is None
    with pytest.raises(ValueError, match='deliver_member'):
        rt.submit_input(sid, 'bypass', 'random')
    assert rt.deliver_member(sid, 'work', 'agent:a', generation=1)['deduped']
    assert rt.deliver_member(sid, 'again', 'agent:b', generation=1)['task_id'] != entry['task_id']


def test_pending_running_callbacks_and_stale_delivery(env):
    rt, state, owner = env
    sid = rt.ensure_member_session(owner, 'main', 'A')['session_id']
    with ThreadPoolExecutor(4) as pool:
        entries = list(pool.map(lambda i: rt.deliver_member(sid, str(i), f'agent:{i}', generation=1), range(4)))
    assert len({e['task_id'] for e in entries}) == 1
    assert sorted(e['strategy'] for e in entries) == ['inbound', 'preempt', 'preempt', 'preempt']
    first = state.assign_next_task(worker_id='engine')
    admit(state, first)
    assert rt.deliver_member(sid, 'follow up', 'agent:4', generation=1)['strategy'] == 'preempt'
    assert len(state.is_task_preempted(first['task_id'])['delivery_ids']) == 4
    assert complete(state, first).status == 'pending'  # finish raced an append
    resumed = state.assign_next_task(worker_id='engine')
    assert resumed['task_id'] == first['task_id']
    admit(state, resumed, preempt=True)
    complete(state, resumed)
    follow = rt.deliver_member(sid, 'next', 'agent:5', generation=1)
    late = rt.queue_result(delivery_id='callback:1', work_id='w', origin_task_id=first['task_id'],
                           session_id=sid, text='worker result', message_type='dispatch_result')
    assert late['strategy'] == 'preempt' and late['task_id'] == follow['task_id']
    assert 'worker result' in state.tasks[late['task_id']].preempt_message
    current = state.assign_next_task(worker_id='engine')
    admit(state, current)
    admit(state, current, preempt=True)
    complete(state, current)
    deferred = rt.queue_result(delivery_id='callback:2', work_id='w2', origin_task_id=first['task_id'],
                               session_id=sid, text='later result', message_type='dispatch_result')
    assert deferred['strategy'] == 'inbound' and state.tasks[deferred['task_id']].session_id == sid
    assert not state.entry_branch_parents
    with pytest.raises(ValueError, match='conflict'):
        rt.deliver_member(sid, 'different', 'agent:5', generation=1)
    with pytest.raises(ValueError, match='not a member'):
        rt.deliver_member(owner, 'wrong', 'agent:6', generation=1)
    state.cancel_session(sid)
    with pytest.raises(ValueError, match='generation'):
        rt.deliver_member(sid, 'late', 'agent:7', generation=1)


def test_registration_failure_and_restart_guard(env, tmp_path):
    rt, state, owner = env
    with patch.object(state._session_store, '_flush', side_effect=OSError('disk')):
        with pytest.raises(OSError):
            rt.ensure_member_session(owner, 'main', 'A', fork_from=owner)
    assert set(state.sessions) == set(state._session_store._registry) == {owner}
    assert not state.child_session_map and not state.parent_children.get(owner)
    sid = rt.ensure_member_session(owner, 'main', 'A')['session_id']
    state.restart_recovery.begin(reason='test')
    with pytest.raises(ValueError, match='stopped'):
        rt.deliver_member(sid, 'late', 'agent:8', generation=1)
    assert not state.tasks


def test_dispatch_callback_reenters_member_session_without_fork(env, tmp_path):
    rt, state, owner = env
    (tmp_path / 'config/nodes/peer.yaml').write_text('id: peer\ntype: ai\nswitchable: false\n')
    sid = rt.ensure_member_session(owner, 'peer', 'A')['session_id']
    child = state.get_or_create_session(channel='internal', conversation_key='agent:worker')
    state._create_task_from_hook_locked(session_id=child, node_id='main', input_data={
        '_dispatch_origin': {'parent_session_id': sid, 'target_generation': 1}})
    complete(state, state.assign_next_task(worker_id='engine'))
    current = state.assign_next_task(worker_id='engine')
    assert current['session_id'] == sid and current['input']['_member_entry']
    assert state.tasks[current['task_id']].node_id == 'peer'
    assert state.sessions[owner].entry_node_id == 'main'
    assert current['input']['inbound_message_type'] == 'dispatch_result'
    admit(state, current)
    complete(state, current)
    assert not state.entry_branch_parents
    assert not any(e['type'] == 'outbound_message' for e in state.eventlog.events)


def test_member_output_chain_returns_final_content(env, tmp_path):
    rt, state, owner = env
    nodes = tmp_path / 'config/nodes'
    (nodes / 'main.yaml').write_text('id: main\ntype: ai\noutput: qa\n')
    (nodes / 'qa.yaml').write_text('id: qa\ntype: ai\noutput: __source__\n')
    sid = rt.ensure_member_session(owner, 'main', 'A')['session_id']
    root = rt.deliver_member(sid, 'work', 'agent:chain', generation=1)['task_id']
    rt.watch(root)
    entry = state.assign_next_task(worker_id='engine')
    admit(state, entry)
    complete(state, entry)
    assert rt.snapshot(root)['busy']
    leaf = state.assign_next_task(worker_id='engine')
    state.complete_task(task_id=leaf['task_id'], worker_id='engine', execution_id=leaf['execution_id'],
                        result={'action': 'finish', 'result': {'text': 'reviewed output'}})
    snapshot = rt.snapshot(root)
    assert not snapshot['busy']
    row = next(t for t in snapshot['tasks'] if t['task_id'] == root)
    assert row['result']['result']['text'] == 'reviewed output'
    assert not any(e['type'] == 'outbound_message' for e in state.eventlog.events)
