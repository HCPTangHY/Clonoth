"""Scoped hit sidecar integration, including actual CRUD and Dream readers."""
from __future__ import annotations

import asyncio
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from engine.builtin import memory_hits as hits
from engine.builtin import knowledge_inject as knowledge
from engine.builtin.dream import _catalog
from engine.dream_budget import plan_dream_batch
from engine.tool_step import result_to_raw


@pytest.fixture(autouse=True)
def isolated_pending(monkeypatch):
    monkeypatch.setattr(hits, "_pending", {})
    monkeypatch.setattr(hits, "_last_flush", {})
    monkeypatch.setattr(knowledge, "_guard_mutation", AsyncMock(return_value=None))


def book(root, scope, name="notes", entry_id="same", **extra):
    path = root / "data/memory" / scope / (name + ".yaml")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"book": name, "entries": [
        {"id": entry_id, "content": scope + "/" + name, "keywords": ["trigger"], **extra}
    ]}))
    return path


def ctx(root, namespace="owner", workspace=""):
    return SimpleNamespace(workspace_root=root, node_id=namespace,
                           workspace_name=workspace, _node_extra={})


def record(root, scope):
    knowledge.invalidate_memory_cache(root, memory_book=scope)
    entries = knowledge.normalize_memory_entries(knowledge.load_memory_catalog(root, memory_book=scope))
    knowledge._record_hits(root, entries)
    return {e["_hit_key"] for e in entries}


def sidecar(root, data):
    path = root / "data/memory/.hit_cache.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return path


def test_catalog_record_delete_flush_reload_is_scoped(tmp_path):
    a = book(tmp_path, "owner", "a")
    b = book(tmp_path, "owner", "b")
    c = book(tmp_path, "owner/@work")
    d = book(tmp_path, "other")
    for scope in ("owner", "owner/@work", "other"):
        record(tmp_path, scope)
    knowledge._flush_hit_cache(tmp_path)
    keys = {hits.hit_key(tmp_path, p, "same") for p in (a, b, c, d)}
    assert set(hits.read_hits(tmp_path)) == keys
    # Cold process: deletion cannot rely on an initialized in-memory cache.
    hits._pending.clear()
    result = asyncio.run(knowledge.manage_memory({"action": "delete", "book": "a", "id": "same"}, ctx(tmp_path)))
    assert result["ok"] and not a.exists()
    hits.flush_hits(tmp_path)
    hits._pending.clear()
    assert set(hits.read_hits(tmp_path)) == keys - {hits.hit_key(tmp_path, a, "same")}
    assert b.exists() and c.exists() and d.exists()
    record(tmp_path, "owner")
    hits.flush_hits(tmp_path)
    assert hits.hit_key(tmp_path, a, "same") not in hits.read_hits(tmp_path)


def test_legacy_ids_not_guessed_and_last_deleted_id_is_removed(tmp_path):
    a = book(tmp_path, "owner", "a")
    b = book(tmp_path, "other", "b")
    now = datetime.now(timezone.utc).isoformat()
    path = sidecar(tmp_path, {"same": now, "unknown": now})
    assert asyncio.run(knowledge.delete_memory({"book": "a", "id": "same"}, ctx(tmp_path)))["ok"]
    assert hits.read_hits(tmp_path)["same"] == now
    assert not _catalog(tmp_path)  # Remaining item is manual, not a maintenance candidate.
    assert hits.read_hits(tmp_path)["same"] == now  # Dream is read-only.
    assert asyncio.run(knowledge.delete_memory({"book": "b", "id": "same"}, ctx(tmp_path, "other")))["ok"]
    assert json.loads(path.read_text()) == {"unknown": now}
    assert not a.exists() and not b.exists()


def test_dream_scoped_view_does_not_rewrite_other_scopes_or_old_hits(tmp_path):
    a = book(tmp_path, "owner", source="auto")
    b = book(tmp_path, "other/@work", source="auto")
    scratch = book(tmp_path, "system.dream", source="auto")
    record(tmp_path, "owner")
    record(tmp_path, "other/@work")
    hits.flush_hits(tmp_path)
    data = hits.read_hits(tmp_path)
    data[hits.hit_key(tmp_path, scratch, "same")] = datetime.now(timezone.utc).isoformat()
    data["legacy"] = "2000-01-01T00:00:00+00:00"
    path = sidecar(tmp_path, data)
    before = path.read_bytes()
    entries = _catalog(tmp_path)
    assert {e['_hit_key'] for e in entries} == {hits.hit_key(tmp_path, p, 'same') for p in (a, b)}
    now = datetime.now(timezone.utc)
    first = plan_dream_batch(entries, data, {}, now)
    second = plan_dream_batch(entries, data, first['state'], now)
    # Each run names its own physical source. Equal IDs in other workspaces
    # must not become merge candidates or supply a timestamp.
    for batch in (first, second):
        row = json.loads(batch['instruction'].splitlines()[-1])
        assert not row['group']
        source = next(e for e in entries if e['_source_ns'] == batch['routes']['notes/same']['ns'])
        assert row['last_hit'] == data[source['_hit_key']]
    assert first['state']['scope'] != second['state']['scope']
    assert path.read_bytes() == before


def test_root_isolation_and_flush_all(tmp_path):
    first, second = tmp_path / "one", tmp_path / "two"
    for root in (first, second):
        book(root, "owner")
        record(root, "owner")
    hits.flush_hits()
    assert hits.read_hits(first) and hits.read_hits(second)
    asyncio.run(knowledge.delete_memory({"book": "notes", "id": "same"}, ctx(first)))
    assert hits.read_hits(first) == {}
    assert hits.read_hits(second)


def test_stale_pending_hit_cannot_resurrect_deleted_entry(tmp_path):
    path = book(tmp_path, "owner")
    record(tmp_path, "owner")
    path.unlink()  # Another process has removed the book before this flush.
    hits.flush_hits(tmp_path)
    assert hits.read_hits(tmp_path) == {}


def test_atomic_failure_retains_sidecar_and_pending_changes(tmp_path, monkeypatch):
    book(tmp_path, "owner")
    path = sidecar(tmp_path, {"legacy": "2026-01-01"})
    before = path.read_bytes()
    record(tmp_path, "owner")
    original = hits.os.replace
    monkeypatch.setattr(hits.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("simulated")))
    hits.flush_hits(tmp_path)
    assert path.read_bytes() == before
    assert hits._pending[tmp_path.resolve()]
    assert not list(path.parent.glob(".hit_cache-*"))
    monkeypatch.setattr(hits.os, "replace", original)
    hits.flush_hits(tmp_path)
    assert len(hits.read_hits(tmp_path)) == 2
    assert not hits._pending[tmp_path.resolve()]


def test_delete_cleanup_retries_after_sidecar_failure(tmp_path, monkeypatch):
    book(tmp_path, "owner")
    record(tmp_path, "owner")
    hits.flush_hits(tmp_path)
    original = hits.os.replace
    monkeypatch.setattr(hits.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("simulated")))
    assert asyncio.run(knowledge.delete_memory({"book": "notes", "id": "same"}, ctx(tmp_path)))["ok"]
    assert hits.read_hits(tmp_path)  # Failed sidecar replacement left original intact.
    monkeypatch.setattr(hits.os, "replace", original)
    hits.flush_hits(tmp_path)
    assert hits.read_hits(tmp_path) == {}


def test_failed_or_denied_book_delete_preserves_hits(tmp_path, monkeypatch):
    path = book(tmp_path, "owner")
    record(tmp_path, "owner")
    hits.flush_hits(tmp_path)
    before = hits.read_hits(tmp_path)
    monkeypatch.setattr(knowledge, "_guard_mutation", AsyncMock(return_value={"ok": False, "error": "denied"}))
    assert not asyncio.run(knowledge.delete_memory({"book": "notes", "id": "same"}, ctx(tmp_path)))["ok"]
    monkeypatch.setattr(knowledge, "_guard_mutation", AsyncMock(return_value=None))
    original = Path.unlink
    def fail(target, *args, **kwargs):
        if target == path:
            raise PermissionError("simulated")
        return original(target, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", fail)
    assert not asyncio.run(knowledge.delete_memory({"book": "notes", "id": "same"}, ctx(tmp_path)))["ok"]
    assert hits.read_hits(tmp_path) == before
    assert path.exists()


def test_manual_read_same_id_scope_and_node_ids_contract_unchanged(tmp_path):
    for scope in ("owner", "owner/@work", "owner/@other", "elsewhere"):
        book(tmp_path, scope, node_ids=["another_node"])
    response = asyncio.run(knowledge.manage_memory({"action": "list", "book": "notes", "id": "same"}, ctx(tmp_path, workspace="work")))
    kind, raw = result_to_raw("manage_memory", response)
    assert kind == "text"
    assert {e["content"] for e in json.loads(raw)} == {"owner/notes", "owner/@work/notes"}
    assert {e["scope"] for e in json.loads(raw)} == {"node", "workspace"}


def test_corrupt_sidecar_is_not_overwritten(tmp_path):
    book(tmp_path, "owner")
    path = sidecar(tmp_path, {})
    path.write_text("{not json")
    record(tmp_path, "owner")
    hits.flush_hits(tmp_path)
    assert path.read_text() == "{not json"
    assert hits._pending[tmp_path.resolve()]


def test_scoped_key_rejects_escape(tmp_path):
    with pytest.raises(ValueError):
        hits.hit_key(tmp_path, tmp_path / "outside.yaml", "same")
    with pytest.raises(ValueError):
        hits._scoped_entry_exists(tmp_path, json.dumps(["../outside.yaml", "same"]))


def test_delete_does_not_scan_or_flush_unrelated_hits(tmp_path, monkeypatch):
    target = book(tmp_path, 'owner', 'target')
    other = book(tmp_path, 'owner', 'other')
    record(tmp_path, 'owner')
    target_key, other_key = [hits.hit_key(tmp_path, p, 'same') for p in (target, other)]
    sidecar(tmp_path, {target_key: 'before', other_key: 'before', 'unrelated': 'legacy'})
    previous = hits._last_flush.copy()
    main_thread = threading.get_ident()
    threads = []
    read = hits.read_hits

    def track_read(root):
        threads.append(threading.get_ident())
        return read(root)

    with monkeypatch.context() as patch:
        patch.setattr(hits, 'read_hits', track_read)
        patch.setattr(Path, 'rglob', lambda *a: pytest.fail('unexpected full scan'))
        patch.setattr(hits, '_book_ids', lambda *a: pytest.fail('unrelated book read'))
        assert asyncio.run(knowledge.delete_memory({'book': 'target', 'id': 'same'}, ctx(tmp_path)))['ok']
    assert threads and main_thread not in threads
    assert hits._last_flush == previous
    assert set(hits._pending[tmp_path.resolve()]) == {other_key}
    assert read(tmp_path) == {other_key: 'before', 'unrelated': 'legacy'}


def test_flush_reads_each_book_once_and_rechecks_deleted_ids(tmp_path, monkeypatch):
    path = book(tmp_path, 'owner')
    rows = [{'id': str(i), 'content': 'test'} for i in range(37)]
    path.write_text(yaml.safe_dump({'entries': rows}))
    keys = record(tmp_path, 'owner')
    removed = hits.hit_key(tmp_path, path, rows.pop()['id'])
    path.write_text(yaml.safe_dump({'entries': rows}))
    reads = []
    original = hits._book_ids

    def count(p):
        reads.append(p)
        return original(p)

    monkeypatch.setattr(hits, '_book_ids', count)
    hits.flush_hits(tmp_path)
    assert reads == [path.resolve()]
    assert set(hits.read_hits(tmp_path)) == keys - {removed}


def test_retry_rechecks_legacy_id_after_failed_cleanup(tmp_path, monkeypatch):
    book(tmp_path, 'owner')
    sidecar(tmp_path, {'same': 'legacy'})
    with monkeypatch.context() as patch:
        patch.setattr(hits.os, 'replace', lambda *a: (_ for _ in ()).throw(OSError('disk full')))
        assert asyncio.run(knowledge.delete_memory({'book': 'notes', 'id': 'same'}, ctx(tmp_path)))['ok']
    book(tmp_path, 'other')
    hits.flush_hits(tmp_path)
    assert hits.read_hits(tmp_path) == {'same': 'legacy'}


def test_catalog_reuses_unchanged_books_and_detects_external_edits(tmp_path, monkeypatch):
    first = book(tmp_path, 'owner', 'a')
    second = book(tmp_path, 'owner', 'b')
    reads = []
    original = Path.read_text

    def read(path, *args, **kwargs):
        reads.append(path)
        return original(path, *args, **kwargs)

    def load():
        return [e['content'] for e in knowledge.load_memory_catalog(tmp_path, memory_book='owner')]

    monkeypatch.setattr(Path, 'read_text', read)
    assert load() == load() == ['owner/a', 'owner/b']
    assert reads == [first, second]
    old = first.stat()
    replacement = first.with_suffix('.new')
    replacement.write_text(original(first).replace('owner/a', 'owner/c'))
    os.utime(replacement, ns=(old.st_atime_ns, old.st_mtime_ns))
    replacement.replace(first)
    assert load() == ['owner/c', 'owner/b']
    assert reads == [first, second, first]
    second.unlink()
    third = book(tmp_path, 'owner', 'd')
    assert load() == ['owner/c', 'owner/d']
    assert reads[-1] == third and len(reads) == 4
    knowledge._invalidate_cache(tmp_path, memory_book='owner', path=first)
    assert load() == ['owner/c', 'owner/d']
    assert len(reads) == 5 and reads[-1] == first
    first.write_text('entries: [')
    assert load() == ['owner/d']
    knowledge.invalidate_memory_cache(tmp_path, memory_book='owner')
    assert load() == ['owner/d'] and reads[-2:] == [first, third]


@pytest.mark.asyncio
async def test_dynamic_rebuild_keeps_loop_responsive_and_cancellation_safe(monkeypatch):
    from engine.inference import message_assembly as assembly

    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    finished = asyncio.Event()
    release = threading.Event()
    messages = []

    def render(snapshot, **kwargs):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        snapshot.append({'role': 'user', 'content': 'cancelled'})
        loop.call_soon_threadsafe(finished.set)
        return snapshot[-1]

    monkeypatch.setattr(assembly, 'rebuild_dynamic_context', render)
    task = asyncio.create_task(assembly.rebuild_dynamic_context_async(messages))
    try:
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    await asyncio.wait_for(finished.wait(), 3)
    assert messages == []
