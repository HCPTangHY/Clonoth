"""Small per-session notification cursors. Call under SupervisorState._lock.

The registry owns durability. EventLog carries only invalidations, never a reader
identity or another user's read position. Approvals remain owned by Supervisor.
"""
from __future__ import annotations

import logging
from collections import Counter
from typing import Any

from .types import ApprovalStatus, TaskStatus

log = logging.getLogger(__name__)


def reader_key(user: str | None) -> str:
    return f"user:{user}" if user else "machine"


def _entry(st, sid: str) -> dict | None:
    row = st._session_store._registry.get(sid)
    if (sid not in st.sessions or not row or row.get("reset") or row.get("channel") != "web"
            or row.get("is_child") or row.get("parent_session_id")):
        return None
    return row


def pending_counts(st) -> Counter:
    return Counter(st._route_session_id_for_session_locked(a.session_id)
                   for a in st.approvals.values() if a.status == ApprovalStatus.pending)


def running_sessions(st) -> set[str]:
    return {st._route_session_id_for_task_locked(t) for t in st.tasks.values()
            if t.status in (TaskStatus.pending, TaskStatus.running, TaskStatus.suspended)
            and not t.caller_task_id and not t.input.get("_system_task")
            and not t.input.get("_async_dispatch") and not t.input.get("_dispatch_origin")
            and not t.input.get("schedule_id")}


def snapshot(st, sid: str, reader: str, pending: Counter | None = None) -> dict[str, Any] | None:
    row = _entry(st, sid)
    if row is None:
        return None
    head = row.get("notification") or {}
    return {
        "last_notification_seq": head.get("seq", 0),
        "last_notification_type": head.get("kind", ""),
        "last_notification_at": head.get("at", ""),
        "last_read_seq": head.get("readers", {}).get(reader, 0),
        "pending_approvals": (pending if pending is not None else pending_counts(st))[sid],
    }


def changed(st, sid: str, cause: str, seq: int = 0, *, source_id: str = "") -> None:
    """A missed invalidation is recoverable from the next authenticated snapshot."""
    if _entry(st, sid) is None:
        return
    try:
        payload = {"cause": cause, "notification_seq": seq, "source_id": source_id}
        if cause in ("approval", "decided"):
            payload["pending_approvals"] = pending_counts(st)[sid]
        st.eventlog.append(session_id=sid, component="supervisor", type_="session_notification",
                           payload=payload, transient=True)
    except Exception:
        log.exception("Could not broadcast notification change for %s", sid)


def record(st, event: dict) -> None:
    """Called only after user-facing routing, never from task lifecycle events."""
    payload = event["payload"]
    if event["type"] == "outbound_message":
        kind = payload.get("action_type")
        if kind not in ("finish", "ask", "fail") or payload.get("defer_notification"):
            return
        if not str(payload.get("text") or "").strip() and not payload.get("attachments"):
            return  # Empty finish closes the streaming card only.
    else:
        kind = payload.get("notification_type")
        if kind not in ("goal_completed", "goal_blocked", "goal_needs_user"):
            return
    sid = event["session_id"]
    row = _entry(st, sid)
    if row is None:
        return
    prior = row.get("notification") or {}
    # The event log can rotate. A read cursor must never consume a newer reply.
    seq = max(event["seq"], prior.get("seq", 0) + 1)
    row["notification"] = {"seq": seq, "kind": kind, "at": event["ts"],
                           "readers": prior.get("readers", {})}
    # Best effort, as for session metadata: notification storage must not fail
    # a delivered reply or send a Goal back into the execution loop.
    st._session_store._flush()
    changed(st, sid, kind, seq, source_id=event["event_id"])


def mark_read(st, sid: str, reader: str, seq: int) -> dict | None:
    row = _entry(st, sid)
    if row is None:
        return None
    head = row.get("notification") or {}
    readers = head.get("readers", {})
    # A late acknowledgement for A does not acknowledge B, even if the client
    # supplied a future sequence. Repeated reads do not flush or broadcast.
    if seq == head.get("seq") and seq > readers.get(reader, 0):
        row["notification"] = {**head, "readers": {**readers, reader: seq}}
        try:
            st._session_store._flush(raise_errors=True)
        except Exception:
            row["notification"] = head
            raise
        changed(st, sid, "read")
    return snapshot(st, sid, reader)
