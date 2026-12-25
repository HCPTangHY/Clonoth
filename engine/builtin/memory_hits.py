"""Scoped memory hit timestamps shared by injection and Dream."""
from __future__ import annotations

import atexit
import json
import logging
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger(__name__)

try:  # POSIX
    import fcntl as _fcntl
except ImportError:  # Windows
    _fcntl = None
    import msvcrt as _msvcrt


def _lock_exclusive(handle) -> None:
    """Block until this process holds the cross-process sidecar lock.

    POSIX uses flock; Windows locks the first byte with msvcrt (the lock file
    is opened in append mode and may be empty, which locking allows). Both are
    released when the handle closes.
    """
    if _fcntl is not None:
        _fcntl.flock(handle, _fcntl.LOCK_EX)
        return
    handle.seek(0)
    while True:
        try:
            _msvcrt.locking(handle.fileno(), _msvcrt.LK_LOCK, 1)
            return
        except OSError:
            # LK_LOCK gives up after ~10 s of retries; keep waiting like flock.
            continue
_lock = threading.Lock()
_pending: dict[Path, dict[str, str | None]] = {}
_last_flush: dict[Path, float] = {}
_FLUSH_INTERVAL = 600


def hit_key(root: Path, book_path: Path, entry_id: str) -> str:
    """Use the physical book path, not its optional display name, as identity."""
    relative = book_path.resolve().relative_to((root / "data" / "memory").resolve())
    return json.dumps([relative.as_posix(), entry_id], ensure_ascii=False, separators=(",", ":"))


def read_hits(root: Path) -> dict[str, str]:
    path = root / "data" / "memory" / ".hit_cache.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError("invalid memory hit cache")
    return {k: v for k, v in value.items() if isinstance(k, str) and isinstance(v, str)}


_SAFE_LOADER = getattr(yaml, 'CSafeLoader', yaml.SafeLoader)


def _book_ids(path: Path) -> set[str]:
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_SAFE_LOADER)
    except FileNotFoundError:
        return set()
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return set()
    return {str(e.get("id") or "").strip() for e in entries if isinstance(e, dict)}


def _scoped_entry_exists(root: Path, key: str, books: dict[Path, set[str]] | None = None) -> bool:
    identity = json.loads(key)
    if (not isinstance(identity, list) or len(identity) != 2
            or not all(isinstance(part, str) and part for part in identity)):
        raise ValueError("invalid scoped memory hit key")
    relative, entry_id = identity
    if Path(relative).is_absolute() or Path(relative).suffix != ".yaml":
        raise ValueError("invalid memory book path")
    base = (root / "data" / "memory").resolve()
    path = (base / relative).resolve()
    path.relative_to(base)
    if books is None:
        books = {}
    if path not in books:
        books[path] = _book_ids(path)
    return entry_id in books[path]


def _flush_locked(root: Path, *, only: str | None = None) -> None:
    pending = _pending.get(root)
    if not pending:
        return
    changes = pending if only is None else {only: pending[only]}
    directory = root / "data" / "memory"
    directory.mkdir(parents=True, exist_ok=True)
    # Merge only our changes under a process-shared lock; Dream never rewrites
    # a filtered view of the file. Other namespaces' timestamps stay intact.
    with (directory / ".hit_cache.lock").open("a") as guard:
        _lock_exclusive(guard)
        data = read_hits(root)
        # Keep this index local to a single locked merge. Never use the prompt
        # cache here: another process may have deleted an entry since injection.
        books: dict[Path, set[str]] = {}
        legacy = set()
        for key, timestamp in changes.items():
            if timestamp is None:
                data.pop(key, None)
                entry_id = json.loads(key)[1]
                if entry_id in data:
                    legacy.add(entry_id)
            elif not _scoped_entry_exists(root, key, books):
                data.pop(key, None)
            else:
                data[key] = max(timestamp, data.get(key, ""))
        # A legacy ID has no owner. Remove it only after its last copy is gone.
        if legacy:
            for path in directory.rglob('*.yaml'):
                path = path.resolve()
                path.relative_to(directory.resolve())
                legacy.difference_update(books[path] if path in books else _book_ids(path))
                if not legacy:
                    break
            for entry_id in legacy:
                data.pop(entry_id, None)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory,
                                             prefix=".hit_cache-", delete=False) as output:
                temporary = Path(output.name)
                json.dump(data, output, ensure_ascii=False)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, directory / ".hit_cache.json")
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    if only is None:
        pending.clear()
        _last_flush[root] = time.monotonic()
    else:
        # A deletion must not postpone the normal flush of unrelated hits.
        pending.pop(only)


def flush_hits(root: Path | None = None) -> None:
    with _lock:
        for target in ([root.resolve()] if root is not None else list(_pending)):
            try:
                _flush_locked(target)
            except Exception:
                log.warning("Memory hit cache flush failed; pending changes retained", exc_info=True)


def record_hits(root: Path, entries: list[dict[str, Any]]) -> None:
    from datetime import datetime, timezone

    root = root.resolve()
    timestamp = datetime.now(timezone.utc).isoformat()
    with _lock:
        changes = _pending.setdefault(root, {})
        for entry in entries:
            key = entry.get("_hit_key")
            if isinstance(key, str) and key:
                changes[key] = timestamp
        last = _last_flush.setdefault(root, time.monotonic())
        due = bool(changes) and time.monotonic() - last > _FLUSH_INTERVAL
    if due:
        flush_hits(root)


def forget_hit(root: Path, book_path: Path, entry_id: str) -> None:
    """Delete the exact scope, including a cold sidecar, without guessing legacy IDs."""
    root = root.resolve()
    with _lock:
        changes = _pending.setdefault(root, {})
        key = hit_key(root, book_path, entry_id)
        changes[key] = None
        try:
            _flush_locked(root, only=key)
        except Exception:
            log.warning("Memory deleted but hit cache cleanup is pending", exc_info=True)


# One registration on the shared module, rather than one per injectable plugin.
# Abrupt process termination may still lose the unflushed interval, as before.
atexit.register(flush_hits)
