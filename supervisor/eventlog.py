from __future__ import annotations

import asyncio
import json
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


SYSTEM_SESSION_ID = "__system__"
_MAX_MEMORY_EVENTS = 1000
_MAX_MEMORY_EVENT_BYTES = 16 * 1024 * 1024
_TAIL_READ_BLOCK_BYTES = 1024 * 1024
_SUBSCRIBER_QUEUE_MAXSIZE = 2048


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _enqueue_bounded(queue: asyncio.Queue, evt: dict[str, Any]) -> None:
    """Enqueue an event on its owning event loop without unbounded growth."""
    try:
        queue.put_nowait(evt)
    except asyncio.QueueFull:
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
        try:
            queue.put_nowait(evt)
        except asyncio.QueueFull:
            pass


@dataclass(frozen=True)
class EventAppendResult:
    event: dict[str, Any]


class EventLog:
    """Append-only JSONL event log.

    - 一行一个 JSON（UTF-8）
    - 维护 seq 单调递增（用于轮询 after_seq）
    - 进程内缓存 events，用于快速查询
    """

    def __init__(self, path: Path, run_id: str):
        self._path = path
        self._run_id = run_id
        self._lock = threading.Lock()
        self._events: list[dict[str, Any]] = []
        self._seq: int = 0
        # [WS events 2026-05-17] Why: WebSocket clients need live updates while
        # EventLog remains the durable source of truth. How: keep per-session
        # asyncio.Queue subscribers beside the append-only memory buffer. Purpose:
        # append() can fan out each new event without changing persistence or the
        # existing polling API.
        self._subscribers: dict[str, list[tuple[asyncio.Queue, asyncio.AbstractEventLoop | None]]] = {}
        # [WS events 2026-05-19] Why: the web client needs an all-session stream
        # in addition to the existing per-session stream. How: keep a separate
        # subscriber list that append() fans out to after the session-specific
        # queues. Purpose: add global observation without changing session
        # isolation for subscribe()/unsubscribe().
        self._global_subscribers: list[tuple[asyncio.Queue, asyncio.AbstractEventLoop | None]] = []

        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._load_existing()

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def events(self) -> list[dict[str, Any]]:
        return self._events

    @property
    def current_seq(self) -> int:
        with self._lock:
            return self._seq

    @property
    def path(self) -> Path:
        return self._path

    def _load_existing(self) -> None:
        if not self._path.exists():
            return

        max_seq = 0
        recent_events: list[dict[str, Any]] = []
        # Why: ClonothZX can have hundreds of megabytes of historical events,
        # including old windows with very large task snapshots. How: read only a
        # bounded tail of the JSONL file, then parse that tail. Purpose: avoid the
        # startup RSS spike caused by parsing every old line or by sliding a
        # 5000-event window across historical large snapshots.
        for line in self._read_recent_lines():
            line = line.strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                continue
            recent_events.append(evt)
            seq = evt.get("seq")
            if isinstance(seq, int) and seq > max_seq:
                max_seq = seq

        self._seq = max_seq
        self._events = recent_events[-_MAX_MEMORY_EVENTS:]

    def _read_recent_lines(self) -> list[str]:
        """Return raw JSONL lines from the bounded file tail."""
        chunks: list[bytes] = []
        total_read = 0
        newline_count = 0
        with self._path.open("rb") as f:
            f.seek(0, 2)
            pos = f.tell()
            while pos > 0 and newline_count <= _MAX_MEMORY_EVENTS and total_read < _MAX_MEMORY_EVENT_BYTES:
                read_size = min(_TAIL_READ_BLOCK_BYTES, pos, _MAX_MEMORY_EVENT_BYTES - total_read)
                if read_size <= 0:
                    break
                pos -= read_size
                f.seek(pos)
                chunk = f.read(read_size)
                chunks.append(chunk)
                total_read += len(chunk)
                newline_count += chunk.count(b"\n")

            # Why: if the bounded tail starts in the middle of a line, parsing it
            # would create a spurious JSON error and could displace a real event.
            # How: check the byte just before the buffer; if it is not a newline,
            # drop the first split line. Purpose: keep only complete JSONL rows.
            starts_with_complete_line = pos == 0
            if pos > 0:
                f.seek(pos - 1)
                starts_with_complete_line = f.read(1) == b"\n"

        data = b"".join(reversed(chunks))
        raw_lines = data.splitlines()
        if not starts_with_complete_line and raw_lines:
            raw_lines = raw_lines[1:]
        raw_lines = raw_lines[-_MAX_MEMORY_EVENTS:]
        return [line.decode("utf-8", errors="replace") for line in raw_lines]

    def append(
        self,
        *,
        session_id: str,
        component: str,
        type_: str,
        payload: dict[str, Any] | None = None,
        transient: bool = False,
    ) -> dict[str, Any]:
        payload = payload or {}

        with self._lock:
            self._seq += 1
            seq = self._seq

            evt = {
                "schema_version": 1,
                "seq": seq,
                "event_id": str(uuid.uuid4()),
                "ts": _now().isoformat(),
                "run_id": self._run_id,
                "session_id": session_id,
                "component": component,
                "type": type_,
                "payload": payload,
            }

            if not transient:
                line = json.dumps(evt, ensure_ascii=False)
                with self._path.open("a", encoding="utf-8") as f:
                    f.write(line + "\n")

            self._events.append(evt)
            # Trim with hysteresis to prevent unbounded memory growth
            if len(self._events) > _MAX_MEMORY_EVENTS + 100:
                self._events = self._events[-_MAX_MEMORY_EVENTS:]

            # Dispatch under self._lock via loop.call_soon_threadsafe so
            # concurrent callers across worker threads and the event loop
            # enqueue strictly in monotonic seq order without cross-thread
            # asyncio.Queue corruption.
            for queue, loop in self._subscribers.get(session_id, ()):
                self._schedule_enqueue(queue, loop, evt)
            for queue, loop in self._global_subscribers:
                self._schedule_enqueue(queue, loop, evt)

        return evt

    @staticmethod
    def _schedule_enqueue(
        queue: asyncio.Queue,
        loop: asyncio.AbstractEventLoop | None,
        evt: dict[str, Any],
    ) -> None:
        if loop is not None:
            if loop.is_closed():
                return
            try:
                loop.call_soon_threadsafe(_enqueue_bounded, queue, evt)
            except RuntimeError:
                return
        else:
            _enqueue_bounded(queue, evt)

    @staticmethod
    def _current_loop_or_none() -> asyncio.AbstractEventLoop | None:
        try:
            return asyncio.get_running_loop()
        except RuntimeError:
            return None

    def subscribe(self, session_id: str) -> asyncio.Queue:
        """Subscribe to new events for one session."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=_SUBSCRIBER_QUEUE_MAXSIZE)
        loop = self._current_loop_or_none()
        with self._lock:
            self._subscribers.setdefault(session_id, []).append((queue, loop))
        return queue

    def unsubscribe(self, session_id: str, queue: asyncio.Queue) -> None:
        """Remove a queue previously returned by subscribe()."""
        with self._lock:
            entries = self._subscribers.get(session_id)
            if not entries:
                return
            kept = [item for item in entries if item[0] is not queue]
            if kept:
                self._subscribers[session_id] = kept
            else:
                self._subscribers.pop(session_id, None)

    def subscribe_global(self) -> asyncio.Queue:
        """Subscribe to all new events across all sessions."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=_SUBSCRIBER_QUEUE_MAXSIZE)
        loop = self._current_loop_or_none()
        with self._lock:
            self._global_subscribers.append((queue, loop))
        return queue

    def unsubscribe_global(self, queue: asyncio.Queue) -> None:
        """Remove a queue previously returned by subscribe_global()."""
        with self._lock:
            self._global_subscribers = [
                item for item in self._global_subscribers if item[0] is not queue
            ]

    def list_events(self, *, session_id: str, after_seq: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            snapshot = list(self._events)
        return [
            e
            for e in snapshot
            if e.get("session_id") == session_id and int(e.get("seq", 0)) > after_seq
        ]

    def list_all_events(self, *, after_seq: int = 0) -> list[dict[str, Any]]:
        """返回所有 session 中 seq > after_seq 的事件。"""
        with self._lock:
            snapshot = list(self._events)
        return [
            e for e in snapshot
            if int(e.get("seq", 0)) > after_seq
        ]

    def last_boot_run_id(self) -> str | None:
        # 从尾部倒序找到最近一次 boot 事件
        for e in reversed(self._events):
            if e.get("type") == "boot":
                return e.get("run_id")
        return None
