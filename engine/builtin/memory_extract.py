"""Built-in supervisor hook handler for automatic memory extraction."""
from __future__ import annotations

from engine.conversation_store import is_dynamic_context

import json
import logging
import threading
import uuid
from pathlib import Path
from typing import Any

from clonoth_runtime import get_bool, get_int, get_str, load_runtime_config


log = logging.getLogger(__name__)

# (executing node, effective memory book, workspace)
_MemoryRoute = tuple[str, str, str]


# Why: the built-in loader discovers handlers from per-file metadata.
# How: declare the handler class, hook methods, and priority in one place.
# Purpose: remove central hard-coded registration while keeping this handler self-describing.
PLUGIN_META = {
    "handler_class": "MemoryExtractHandler",
    "hook_points": [
        ("on_entry_task_complete", "on_task_complete"),
        ("on_inbound_message", "on_inbound"),
    ],
    "priority": 100,
    # Why: memory_extract writes new entries that knowledge_inject must cache-invalidate.
    # How: declare the dependency so loader ensures knowledge_inject loads first.
    # Purpose: fail clearly if knowledge_inject is missing rather than silent runtime errors.
    "requires": ["knowledge_inject"],
    # [AutoC 2026-08-30] system.memory_extractor 节点从 engine/system_nodes/ 迁移为插件声明。
    "nodes": [{"file": "nodes/system.memory_extractor.yaml"}],
}


class MemoryExtractHandler:
    """Handle idle automatic memory extraction through injected callbacks.

    Why: this handler now lives under engine.builtin and therefore cannot import
    supervisor internals. How: every supervisor operation is read from the hook
    context as a callback or plain value. Purpose: keep memory extraction behavior
    while removing the old supervisor -> handler -> supervisor dependency loop.
    """

    name = "memory_extract"

    def __init__(self) -> None:
        # Idle time is session-wide; transcripts and thresholds must never span
        # nodes or workspaces, including when an old branch finishes after a switch.
        self._memory_extract_task_counts: dict[str, int] = {}
        self._memory_extract_pending_task_ids: dict[str, list[str]] = {}
        self._task_routes: dict[str, _MemoryRoute] = {}
        self._memory_extract_timers: dict[str, threading.Timer] = {}
        self._memory_extract_pending: dict[str, dict[_MemoryRoute, dict[str, Any]]] = {}

    def on_task_complete(self, ctx: dict[str, Any]) -> None:
        """Schedule memory extraction after a qualifying entry task finishes."""
        task = ctx.get("task")
        if task is None:
            return
        self._maybe_trigger_memory_extract_locked(ctx=ctx, task=task)

    def on_inbound(self, ctx: dict[str, Any]) -> None:
        """Cancel pending idle extraction when a new inbound message arrives."""
        session_id = str(ctx.get("session_id") or "").strip()
        if not session_id:
            return
        lock = ctx.get("acquire_lock")
        if lock is None:
            self._cancel_memory_extract_idle_locked(session_id)
            return
        # Why: inbound cancellation touches the same handler dictionaries as the
        # timer callback. How: use the injected re-entrant supervisor lock when it
        # is available. Purpose: keep cancellation serialized without importing
        # SupervisorState or reaching into private attributes.
        with lock:
            self._cancel_memory_extract_idle_locked(session_id)

    def _maybe_trigger_memory_extract_locked(self, *, ctx: dict[str, Any], task: Any) -> None:
        """Entry-node finish gate for automatic memory extraction."""
        result = getattr(task, "result", None) or {}
        if result.get("action") != "finish" or not _task_kind_is_node(task):
            return
        task_input = getattr(task, "input", {}) or {}
        task_ctx = task_input.get("task_context") or {}
        node_id = str(getattr(task, "node_id", "") or "").strip()
        # Supervisor also fires this hook for children and maintenance nodes.
        # The task's own entry marker survives a session switch and a branch merge.
        if (not isinstance(task_ctx, dict) or not node_id or node_id.startswith("system.") or node_id == "_worker"
                or task_ctx.get("entry_node_id") != node_id or task_ctx.get("is_system_task")
                or getattr(task, "caller_task_id", None) or any(task_input.get(k) for k in (
                    "_system_task", "_dispatch_origin", "_async_dispatch", "_member_entry",
                    "_output_chain", "child_session_id", "_dispatch_owner_root_task_id",
                    "_execution_origin_task_id", "schedule_id",
                ))):
            return
        if task_input.get("inbound_message_type") in ("dispatch_result", "async_tool_result", "agent_message"):
            return
        task_id_str = str(getattr(task, "task_id", "") or "").strip()
        if not task_id_str or task_id_str.startswith("branch_") or task_id_str in self._task_routes:
            return
        if not ctx.get("workspace_root"):
            return
        workspace_root = Path(ctx["workspace_root"])
        runtime_cfg = load_runtime_config(workspace_root)
        if not get_bool(runtime_cfg, "memory.auto_extract.enabled", False):
            log.debug("memory_extract gate: auto_extract disabled")
            return
        session_id = str(ctx.get("session_id") or getattr(task, "session_id", "") or "").strip()
        if not session_id:
            return
        route = self._source_route(task, workspace_root, session_id)
        if route is None:
            return
        # An explicit write suppresses this turn only. Earlier idle work must
        # still be re-armed after inbound cancellation, even for other nodes.
        task_count = self._memory_extract_task_counts.get(session_id, 0)
        if not _memory_mutation_happened(result):
            task_count += 1
            self._memory_extract_task_counts[session_id] = task_count
            self._task_routes[task_id_str] = route
            self._memory_extract_pending_task_ids.setdefault(session_id, []).append(task_id_str)

        self._cancel_memory_extract_idle_locked(session_id)
        pending = self._prepare_memory_extract_pending_locked(
            ctx=ctx, task=task, workspace_root=workspace_root, runtime_cfg=runtime_cfg,
            session_id=session_id, task_count=task_count, route=route,
        )
        if pending:
            count = len(pending["pending_task_ids"])
            if count >= get_int(runtime_cfg, "memory.auto_extract.min_increment", 6, min_value=1, max_value=100):
                self._dispatch_memory_extract_locked(ctx=ctx, session_id=session_id, pending_extract=pending)
            elif count >= get_int(runtime_cfg, "memory.auto_extract.min_fallback_tasks", 1, min_value=1, max_value=100):
                self._memory_extract_pending.setdefault(session_id, {})[route] = pending

        if self._memory_extract_pending.get(session_id):
            delay = get_int(runtime_cfg, "memory.auto_extract.idle_fallback_delay_sec", 1800, min_value=5, max_value=7200)
            timer = threading.Timer(delay, self._fire_memory_extract_idle, args=[dict(ctx), session_id])
            timer.daemon = True
            self._memory_extract_timers[session_id] = timer
            timer.start()

    @staticmethod
    def _source_route(task: Any, workspace_root: Path, session_id: str) -> _MemoryRoute | None:
        node = str(getattr(task, "node_id", "") or "").strip()
        ns = str((getattr(task, "result", None) or {}).get("_memory_book") or "").strip() or node
        # Only workspace scope comes from the durable session. The current
        # binding may have changed while this task was still running.
        try:
            sessions = json.loads((workspace_root / "data" / "sessions.json").read_text(encoding="utf-8"))
            workspace = sessions.get(session_id, {}).get("workspace") or {}
            ws = str(workspace.get("name") or "").strip()
        except FileNotFoundError:
            ws = ""
        except (OSError, ValueError, AttributeError):
            log.warning("memory_extract: cannot resolve session memory scope; skipping extraction", exc_info=True)
            return None
        return node, ns, ws

    def _prepare_memory_extract_pending_locked(
        self,
        *,
        ctx: dict[str, Any],
        task: Any,
        workspace_root: Path,
        runtime_cfg: dict[str, Any],
        session_id: str,
        task_count: int,
        route: _MemoryRoute | None = None,
    ) -> dict[str, Any] | None:
        """Build the pending extraction payload shared by normal and fallback timers."""
        route = route or self._source_route(task, workspace_root, session_id)
        if route is None:
            return None
        pending_task_ids = [tid for tid in self._memory_extract_pending_task_ids.get(session_id, [])
                            if self._task_routes.get(tid, route) == route]
        if not pending_task_ids:
            return None
        try:
            from engine.conversation_store import ConversationStore

            store = ConversationStore(workspace_root / "data" / "conversations")
            all_msgs = store.load(session_id)
        except Exception as exc:
            log.debug("memory_extract: failed to load ConversationStore for session %s: %s", session_id, exc)
            return None

        # [AutoC 2026-05-24] Why: the pending list is ordered for payload
        # observability, but membership checks should be exact and efficient. How:
        # convert it to a set only for filtering while preserving store order in
        # the resulting messages. Purpose: the transcript stays chronologically
        # readable and includes every message from each pending task.
        pending_task_id_set = set(pending_task_ids)
        task_msgs = [m for m in all_msgs if m.source_task_id in pending_task_id_set]
        min_messages = get_int(runtime_cfg, "memory.auto_extract.min_messages", 4, min_value=1, max_value=200)
        dialogue_msgs = [
            m for m in task_msgs
            if not is_dynamic_context(m) and getattr(m, "role", "") in ("user", "assistant")
            and getattr(m, "message_type", "") not in ("tool_result", "retry_hint", "output_rejected")
            and not (getattr(m, "meta", None) or {}).get("rejected_draft")
            and not (getattr(m, "meta", None) or {}).get("is_rejection")
            and (
                bool(getattr(m, "content", "").strip())
                if isinstance(getattr(m, "content", None), str)
                else bool(getattr(m, "content", None))
                if isinstance(getattr(m, "content", None), list)
                else False
            )
        ]
        if len(dialogue_msgs) < min_messages:
            log.debug(
                "memory_extract: dialogue_msgs=%d < min_messages=%d for session %s",
                len(dialogue_msgs), min_messages, session_id,
            )
            return None
        transcript = _format_transcript_for_extract(task_msgs)
        if not transcript.strip():
            return None

        extractor_node = get_str(runtime_cfg, "memory.auto_extract.node_id", "system.memory_extractor").strip()
        return {
            "session_id": session_id,
            "session_generation": int(getattr(task, "session_generation", 0) or 0),
            "transcript": transcript,
            "task_count": task_count,
            "pending_task_ids": pending_task_ids,
            "extractor_node": extractor_node,
            "kind": getattr(task, "kind", "node"),
            "_source_node_id": route[0],
            "_source_ns": route[1],
            "_source_ws": route[2],
        }

    def _cancel_memory_extract_idle_locked(self, session_id: str) -> None:
        # Keep all prepared routes until the next session-wide idle window.
        timer = self._memory_extract_timers.pop(session_id, None)
        if timer is not None:
            timer.cancel()

    def _dispatch_memory_extract_locked(
        self,
        *,
        ctx: dict[str, Any],
        session_id: str,
        pending_extract: dict[str, Any],
    ) -> None:
        """Dispatch a single source batch and commit only its task ids."""
        sid = str(session_id or "").strip()
        if not sid or not isinstance(pending_extract, dict):
            return
        transcript = str(pending_extract.get("transcript") or "")
        if not transcript.strip():
            return
        session_generation = _safe_int(pending_extract.get("session_generation"), 0)
        if session_generation <= 0:
            current_generation = ctx.get("current_session_generation")
            session_generation = int(current_generation(sid) or 1) if callable(current_generation) else 1
        extractor_node = str(pending_extract.get("extractor_node") or "system.memory_extractor").strip()
        extractor_node = extractor_node or "system.memory_extractor"

        create_task = ctx.get("create_task")
        if not callable(create_task):
            return
        source_node = str(pending_extract.get("_source_node_id") or "").strip()
        source_ns = str(pending_extract.get("_source_ns") or source_node).strip()
        source_ws = str(pending_extract.get("_source_ws") or "").strip()
        workspace_value = ctx.get("workspace_root") or pending_extract.get("workspace_root")
        workspace_root = Path(workspace_value) if workspace_value is not None else None
        mem_root = workspace_root / "data" / "memory" if workspace_root is not None else None
        book_stems: set[str] = set()
        if mem_root is not None and mem_root.exists():
            ns_dir = mem_root / source_ns
            scan_dirs = [ns_dir, mem_root]
            if source_ws:
                scan_dirs.append(ns_dir / f"@{source_ws.lstrip('@')}")
            for scan_dir in scan_dirs:
                if scan_dir.is_dir():
                    book_stems.update(p.stem for p in scan_dir.glob("*.yaml"))
        book_names = sorted(book_stems)
        book_list_header = ""
        if book_names:
            book_list_header = f"当前已有的 memory book 列表：{', '.join(book_names)}\n保存时优先使用已有 book，也可以创建新 book。\n\n"

        child_sid = f"child_{uuid.uuid4().hex[:12]}"
        _extra_input: dict[str, Any] = {}
        if source_ns:
            _extra_input["_memory_route_ns"] = source_ns
            _extra_input["_memory_source_node"] = source_node
        if source_ws:
            _extra_input["_memory_route_ws"] = source_ws
        create_task(
            session_id=sid,
            session_generation=session_generation,
            kind=pending_extract.get("kind") or "node",
            node_id=extractor_node,
            input_data={
                "instruction": book_list_header + transcript,
                "child_session_id": child_sid,
                "_system_task": True,
                "_temporary_memory_session": True,
                **_extra_input,
            },
            continuation={},
            source_inbound_seq=None,
            caller_task_id=None,
        )

        # Commit only tasks actually included; another node may be waiting on
        # its own threshold or on the same session's next idle timer.
        consumed = set(pending_extract.get("pending_task_ids") or [])
        for tid in consumed:
            self._task_routes.pop(tid, None)
        self._memory_extract_pending_task_ids[sid] = [
            tid for tid in self._memory_extract_pending_task_ids.get(sid, []) if tid not in consumed
        ]
        ready = self._memory_extract_pending.get(sid, {})
        ready.pop((source_node, source_ns, source_ws), None)
        if not ready:
            self._memory_extract_pending.pop(sid, None)

    def _fire_memory_extract_idle(self, ctx: dict[str, Any], session_id: str) -> None:
        lock = ctx.get("acquire_lock")
        if lock is None:
            return
        with lock:
            # A cancelled timer may already be waiting for this lock.
            if self._memory_extract_timers.get(session_id) is not threading.current_thread():
                return
            self._memory_extract_timers.pop(session_id, None)
            for pending in list(self._memory_extract_pending.get(session_id, {}).values()):
                self._dispatch_memory_extract_locked(ctx=ctx, session_id=session_id, pending_extract=pending)


def _memory_mutation_happened(task_result: Any) -> bool:
    """Check the recorded actions for explicit manage_memory writes/deletes."""
    if not isinstance(task_result, dict):
        return False
    actions = task_result.get("_tool_actions")
    if not isinstance(actions, list):
        return False
    for item in actions:
        if not isinstance(item, dict) or item.get("name") != "manage_memory":
            continue
        if str(item.get("action") or "").strip().lower() in ("upsert", "delete"):
            return True
    return False


def _task_kind_is_node(task: Any) -> bool:
    """Return whether a task is a node task without depending on task enums."""
    # Why: importing the supervisor task enum would recreate the cycle this move is
    # meant to remove. How: compare the enum value when present, otherwise compare
    # the plain string. Purpose: keep the gate compatible with real tasks and
    # lightweight tests.
    kind = getattr(task, "kind", "")
    value = getattr(kind, "value", kind)
    return str(value) == "node"


def _format_transcript_for_extract(messages: list[Any], *, max_chars: int = 12000) -> str:
    """Format task-scoped messages into readable transcript text."""
    # [AutoC 2026-05-24] Why: memory extraction now receives ConversationStore
    # Message objects selected by source_task_id, and the old [role]\ncontent
    # blocks are harder for the extractor to read. How: format each message as a
    # natural role label such as "User: ..." or "Assistant: ...". Purpose: give
    # the memory extractor only the precise pending-task dialogue in a stable form.
    parts: list[str] = []
    total = 0
    for msg in reversed(messages):
        if is_dynamic_context(msg):
            continue
        if isinstance(msg, dict):
            role = str(msg.get("role") or "")
            content: Any = msg.get("content", "")
            message_type = str(msg.get("message_type") or msg.get("type") or "")
            name = str(msg.get("name") or "")
        else:
            role = str(getattr(msg, "role", "") or "")
            content = getattr(msg, "content", "")
            message_type = str(getattr(msg, "message_type", "") or "")
            name = str(getattr(msg, "name", "") or "")
        if role == "system":
            continue
        if isinstance(content, list):
            # Why: older session message dictionaries can contain multimodal
            # content lists. How: preserve only text parts before formatting.
            # Purpose: avoid leaking raw attachment dictionaries to the extractor.
            texts = [p.get("text", "") for p in content if isinstance(p, dict) and isinstance(p.get("text"), str)]
            content = "\n".join(texts)
        if not isinstance(content, str):
            content = str(content)
        if not content.strip():
            continue
        _m_meta_ext = (msg.get("meta") or msg.get("_meta") or {}) if isinstance(msg, dict) else (getattr(msg, "meta", None) or {})
        if message_type in ("retry_hint", "output_rejected") or (isinstance(_m_meta_ext, dict) and (_m_meta_ext.get("rejected_draft") or _m_meta_ext.get("is_rejection"))):
            continue
        is_tool_result = role == "tool" or message_type == "tool_result"
        if is_tool_result:
            # Skip raw tool outputs (read_file, execute_command, etc.) so memory
            # extractor focuses on user preferences/instructions and assistant replies.
            continue
        limit = 2000
        if len(content) > limit:
            content = content[:limit] + "...<truncated>"
        if role == "user":
            label = "User"
        elif role == "assistant":
            label = "Assistant"
        else:
            label = role.capitalize() if role else "Message"
        line = f"{label}: {content}"
        total += len(line)
        if total > max_chars:
            break
        parts.append(line)
    parts.reverse()
    return "\n\n".join(parts)


def _safe_int(value: Any, default: int) -> int:
    """Convert a value to int with a small fallback."""
    # Why: hook contexts can be supplied by tests or future registries. How: guard
    # integer conversion at the boundary. Purpose: keep timer callbacks best-effort
    # and avoid losing the supervisor thread to malformed context data.
    try:
        return int(value)
    except Exception:
        return default
