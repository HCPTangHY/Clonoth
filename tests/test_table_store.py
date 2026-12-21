"""Supervisor-serialized file operations for a shared Table."""
import hashlib

import pytest

from engine.builtin.agent_table.store import Store


@pytest.fixture
def board(tmp_path):
    table = {'id': 'table_' + 'ab' * 12, 'members': [{'name': 'A'}, {'name': 'B'}],
             'pins': [], 'arbitrary_service_state': {'round': 3}}
    store = Store(tmp_path)
    store.save(table)
    return store, table


def test_passive_unread_rebuilds_without_counting_self_or_direct_mentions(tmp_path, board):
    store, table = board
    a, b = table['members']
    for i in range(205):
        store.post(table, 'A', {'text': str(i)}, f'normal-{i}')
    store.post(table, '发布者', {'text': 'direct', 'mentions': ['B']}, 'direct')
    store.post(table, 'B', {'text': 'noted'}, 'reply')
    assert store.unread(table, a) == 2
    assert store.unread(table, b) == 205
    b['read_after'] = 200
    assert Store(tmp_path).unread(table, b) == 5
    b['read_after'] = 206
    assert store.unread(table, b) == 0


def test_chat_paging_pins_and_retry_after_reload(tmp_path, board):
    store, table = board
    args = {'text': '请核对实验记录。', 'mentions': ['B', 'B']}
    first = store.post(table, 'A', args, 'task-a:msg_1')
    assert first['id'] == 1 and first['mentions'] == ['B']
    reply = store.post(table, 'B', {'text': '已核对', 'reply_to': 1}, 'msg:2')
    assert reply['id'] == 2
    pin = {'pin': 1}
    assert not store.post(table, 'B', pin, 'pin-1')['mentions']
    assert table['pins'] == [1]
    store.post(table, 'B', {'unpin': 1}, 'unpin-1')
    store.save(table)
    store = Store(tmp_path)
    assert store.load_all() == [table]
    table, = store.load_all()
    store.post(table, 'B', pin, 'pin-1')
    assert table['pins'] == []
    assert store.post(table, 'A', args, 'task-a:msg_1') == first
    assert store.messages(table, limit=1) == [first]
    assert store.messages(table, after=1) == [reply]
    assert store.messages(table, after=2) == []
    with pytest.raises(ValueError):
        store.post(table, 'B', args, 'task-a:msg_1')
    with pytest.raises(ValueError):
        store.post(table, 'A', {'text': 'unknown', 'mentions': ['C']}, 'msg:3')
    with pytest.raises(ValueError):
        store.post(table, 'A', {'text': 'unknown', 'reply_to': 100}, 'msg:4')
    assert store.post(table, 'A', {'text': 'next'}, 'msg:5')['id'] == 3


def test_todo_claim_dependency_and_retries(tmp_path, board):
    store, table = board
    create = {'action': 'create', 'title': 'research'}
    initial = store.todo(table, 'A', create, 'a:1')
    assert Store(tmp_path).todo(table, 'A', create, 'a:1') == initial
    assert initial['revision'] == 1
    store.todo(table, 'B', {'action': 'create', 'title': 'review', 'depends_on': [1]}, 'b:1')
    with pytest.raises(ValueError, match='cycle'):
        store.todo(table, 'A', {'action': 'update', 'id': 1, 'depends_on': [2]}, 'a:2')
    with pytest.raises(ValueError):
        store.todo(table, 'A', {'action': 'update', 'id': 2, 'depends_on': [3]}, 'a:3')
    assert store.todo(table, 'A', {'action': 'list'}, '')['revision'] == 2
    claim = {'action': 'claim', 'id': 1}
    store.todo(table, 'A', claim, 'a:4')
    for action in ('claim', 'update', 'release', 'complete'):
        with pytest.raises(PermissionError):
            store.todo(table, 'B', {'action': action, 'id': 1}, 'b:2')
    store.todo(table, 'A', {'action': 'release', 'id': 1}, 'a:5')
    store.todo(table, 'B', claim, 'b:3')
    assert store.todo(table, 'A', claim, 'a:4')['items'][0]['owner'] == 'B'
    store.todo(table, 'A', {'action': 'claim', 'id': 2}, 'a:6')
    with pytest.raises(ValueError, match='unfinished'):
        store.todo(table, 'A', {'action': 'complete', 'id': 2}, 'a:7')
    store.todo(table, 'B', {'action': 'complete', 'id': 1, 'note': 'data'}, 'b:4')
    final = store.todo(table, 'A', {'action': 'complete', 'id': 2}, 'a:8')
    assert all(t['status'] == 'completed' for t in final['items'])
    assert final['items'][0]['note'] == 'data'


def test_result_compare_and_swap(tmp_path, board):
    store, table = board
    assert store.result(table, {}, '') == {'text': '', 'revision': 0}
    update = {'text': '# 研究结果\n\n已验证。\n', 'revision': 0}
    assert store.result(table, update, 'save') == {**update, 'revision': 1}
    reloaded = Store(tmp_path)
    assert reloaded.result(table, update, 'save')['revision'] == 1
    for invalid in ({'text': 'old'}, {'text': 'old', 'revision': 0}):
        with pytest.raises(ValueError):
            reloaded.result(table, invalid, 'new')
    assert reloaded.result(table, {}, '')['text'] == update['text']


def test_documents_independent_and_patch_retries(tmp_path, board):
    store, table = board
    notes = {'document': 'notes'}
    assert store.result(table, notes, '') == {'text': '', 'revision': 0}
    saved = store.result(table, {'text': 'final', 'revision': 0}, 'publish')
    append = {**notes, 'append': '调查\r\nA.+\n', 'revision': 0}
    first = store.result(table, append, 'a')
    assert first == {'text': append['append'], 'revision': 1}
    assert Store(tmp_path).result(table, append, 'a') == first
    patch = {**notes, 'search': 'A.+', 'replace': '', 'revision': 1}
    second = store.result(table, patch, 'b')
    assert second == {'text': '调查\r\n\n', 'revision': 2}
    reloaded = Store(tmp_path)
    assert reloaded.result(table, patch, 'b') == second
    assert reloaded.result(table, notes, '') == second
    assert reloaded.result(table, {'document': 'result'}, '') == saved
    assert reloaded.result(table, {}, '') == saved
    for change in ({'replace': 'x'}, {'search': '调查'}, {'revision': 2}):
        with pytest.raises(ValueError, match='reused'):
            reloaded.result(table, {**patch, **change}, 'b')
    with pytest.raises(ValueError, match='stale'):
        reloaded.result(table, append, 'a')
    assert reloaded.result(table, notes, '') == second


def test_result_old_header_and_patch_cas(tmp_path, board):
    store, table = board
    path = tmp_path / 'data' / 'tables' / table['id'] / 'result.md'
    identity = hashlib.sha256(b'old').hexdigest()
    path.write_bytes(f'<!-- table-result 4 {identity} -->\nfirst'.encode())
    assert store.result(table, {'text': 'first', 'revision': 3}, 'old')['revision'] == 4
    with pytest.raises(ValueError, match='reused'):
        store.result(table, {'append': 'first', 'revision': 3}, 'old')
    append = {'append': '\nsecond', 'revision': 4}
    assert store.result(table, append, 'new') == {'text': 'first\nsecond', 'revision': 5}
    with pytest.raises(ValueError, match='reused'):
        store.result(table, {'text': 'first\nsecond', 'revision': 4}, 'new')
    patch = {'search': 'second', 'replace': 'third', 'revision': 4}
    with pytest.raises(ValueError, match='stale'):
        store.result(table, patch, 'other')
    assert store.result(table, {**patch, 'revision': 5}, 'other') == {'text': 'first\nthird', 'revision': 6}
    assert store.result(table, {'text': '', 'revision': 6}, 'clear') == {'text': '', 'revision': 7}


def test_document_validation_preserves_data(board):
    store, table = board
    original = store.result(table, {'text': 'aaa', 'revision': 0}, 'seed')
    for edit in (
        {'append': 'x', 'text': 'x'}, {'append': 'x', 'search': 'aaa', 'replace': 'y'},
        {'text': 'x', 'search': 'aaa', 'replace': ''}, {'append': ''}, {'append': False},
        {'search': 'aa', 'replace': 'x'}, {'search': 'a', 'replace': ''}, {'search': 'aaa'},
        {'replace': ''}, {'search': '', 'replace': 'x'}, {'search': 'a.*', 'replace': 'x'},
        {'search': 'aaa', 'replace': 0}, {'append': 'x', 'revision': True},
        {'document': '../result'}, {'document': 'other'}, {'document': []},
    ):
        with pytest.raises(ValueError):
            store.result(table, {'revision': 1, **edit}, 'invalid')
    for edit in ({'append': 'x'}, {'search': 'a', 'replace': 'b'}):
        with pytest.raises(ValueError, match='revision'):
            store.result(table, edit, 'missing')
    assert store.result(table, {}, '') == original


def test_patch_document_size_limit(board):
    store, table = board
    store.result(table, {'text': 'x' * 199999, 'revision': 0}, 'seed')
    full = store.result(table, {'append': '末', 'revision': 1}, 'add')
    assert len(full['text']) == 200000
    for edit in ({'append': 'x'}, {'search': '末', 'replace': '末尾'}):
        with pytest.raises(ValueError, match='200000'):
            store.result(table, {**edit, 'revision': 2}, 'oversize')
    assert store.result(table, {}, '') == full


def test_invalid_paths_and_partial_chat(tmp_path, board):
    store, table = board
    with pytest.raises(ValueError):
        store.save({'id': 'table_../../escape'})
    store.post(table, 'A', {'text': 'ok'}, 'msg:1')
    path = tmp_path / 'data' / 'tables' / table['id'] / 'messages.jsonl'
    with path.open('ab') as f:
        f.write(b'{"id":2')
    with pytest.raises(ValueError):
        Store(tmp_path).post(table, 'B', {'text': 'not appended'}, 'msg:2')
    assert path.read_bytes().endswith(b'{"id":2')
