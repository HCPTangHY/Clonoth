"""Persistent session registry — data/sessions.json.

将 session 信息独立持久化，不再依赖 eventlog 的 session_created 事件回放。
即使 eventlog 因文件轮转或内存截断丢失了 session_created 事件，
session 信息仍可从此文件完整恢复。

文件格式：
{
  "af4fdfc5-...": {
    "session_id": "af4fdfc5-...",
    "channel": "discord_dm",
    "conversation_key": "discord:1491668801836548166",
    "created_at": "2026-04-15T...",
    "reset": false,
    "entry_node_id": ""
  },
  ...
}

写入策略：
- 内存中维护完整 registry 副本，写入时直接序列化内存数据
- 原子写入：先写临时文件，再 os.replace 覆盖目标文件
- 线程安全：所有写入方法由调用方在 SupervisorState._lock 内调用
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from ._helpers import SessionInfo, _now

logger = logging.getLogger(__name__)


def _session_info_to_entry(info: SessionInfo) -> dict[str, Any]:
    """Serialize SessionInfo to a sessions.json entry dict.

    Auto-serializes all dict-typed and str-typed fields beyond the fixed
    positional ones, so adding a new field to SessionInfo automatically
    persists it without touching this function.
    """
    import dataclasses as _dc
    entry: dict[str, Any] = {
        "session_id": info.session_id,
        "channel": info.channel,
        "conversation_key": info.conversation_key,
        "created_at": info.created_at.isoformat(),
        "updated_at": info.updated_at.isoformat() if info.updated_at else info.created_at.isoformat(),
        "reset": False,
        "entry_node_id": info.entry_node_id,
    }
    for f in _dc.fields(info):
        if f.name in entry:
            continue
        val = getattr(info, f.name, None)
        if isinstance(val, dict):
            entry[f.name] = dict(val)
        elif isinstance(val, str):
            entry[f.name] = val
    return entry


def _session_info_from_entry(
    sid: str,
    entry: dict[str, Any],
    created_at: datetime,
    updated_at: datetime,
) -> SessionInfo:
    """Construct SessionInfo from a sessions.json entry.

    Reads all known fields from the dict, applying type guards. Unknown fields
    are silently ignored so adding a new SessionInfo field only requires adding
    a default in the dataclass — this function picks it up automatically for
    dict fields via the loop below.
    """
    # Fixed positional fields
    info = SessionInfo(
        session_id=str(entry.get("session_id") or sid),
        channel=str(entry.get("channel") or ""),
        conversation_key=str(entry.get("conversation_key") or ""),
        created_at=created_at,
        updated_at=updated_at,
        entry_node_id=str(entry.get("entry_node_id") or ""),
    )
    from .session_approval import stored_approval_rules
    info.approval_rules = stored_approval_rules(entry.get("approval_rules"))
    # Auto-restore any dict-typed fields (provider_override, workspace, ...)
    # that have a default_factory=dict on SessionInfo.
    import dataclasses as _dc
    for f in _dc.fields(info):
        if f.name in ("session_id", "channel", "conversation_key",
                      "created_at", "updated_at", "entry_node_id"):
            continue
        raw = entry.get(f.name)
        if f.default_factory is dict and isinstance(raw, dict):  # type: ignore[arg-type]
            setattr(info, f.name, dict(raw))
        elif isinstance(f.default, str) and isinstance(raw, str):
            setattr(info, f.name, raw)
    return info


class SessionStore:
    """管理 data/sessions.json 的读写。

    线程安全：写入方法（on_session_created / on_session_reset / remove_session）
    由调用方在 SupervisorState._lock 内调用，无需自带锁。
    """

    def __init__(self, path: Path):
        self._path = path
        # 内存中保存完整的 raw dict 副本，避免每次写入前重新读文件
        self._registry: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------ #
    #  启动时加载
    # ------------------------------------------------------------------ #

    def load(self) -> tuple[dict[str, SessionInfo], dict[str, str], dict[tuple[str, str, str], str], dict[str, set[str]]]:
        """从 sessions.json 加载 session 注册表。

        Returns:
            (sessions, conversation_map, child_session_map, parent_children)
            - sessions: session_id -> SessionInfo（仅活跃 session，不含 reset）
            - conversation_map: conversation_key -> session_id
            - child_session_map: (parent_sid, node_id, context_key) -> child_session_id
            - parent_children: parent_session_id -> set of child_session_ids

        Child Session 隔离（Phase A）：启动时从 is_child=true 的 entry 重建映射。
        如果文件不存在或损坏，优雅降级为空 dict。
        """
        if not self._path.exists():
            logger.info("sessions.json not found; will be created on first session")
            # Child Session 隔离（Phase A）：返回 4-tuple 与签名一致
            return {}, {}, {}, {}

        try:
            raw = self._path.read_text(encoding="utf-8").strip()
            if not raw:
                return {}, {}, {}, {}
            data = json.loads(raw)
            if not isinstance(data, dict):
                logger.warning(
                    "sessions.json: root is %s, expected dict; skipping",
                    type(data).__name__,
                )
                return {}, {}, {}, {}
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning("sessions.json: load failed (%s); skipping", exc)
            return {}, {}, {}, {}

        sessions: dict[str, SessionInfo] = {}
        conv_map: dict[str, str] = {}
        # Child Session 隔离（Phase A）：重建 child session 映射
        child_map: dict[tuple[str, str, str], str] = {}
        parent_children: dict[str, set[str]] = {}

        for sid, entry in data.items():
            if not isinstance(entry, dict):
                continue
            # 无论 reset 与否，都保留到内存 registry（完整镜像）
            self._registry[sid] = entry

            # reset 的 session 不加入活跃集合
            if entry.get("reset"):
                continue

            # Child Session 隔离：重建 child session 映射表
            # [2026-06-06] Why: dispatch sessions created via /v1/inbound before
            # the is_child patch only have parent_session_id but no is_child flag.
            # How: treat any entry with parent_session_id as a child session.
            # Purpose: both old and new dispatch sessions are correctly classified.
            _has_parent = bool(str(entry.get("parent_session_id") or "").strip())
            if entry.get("is_child") or _has_parent:
                parent_sid = str(entry.get("parent_session_id") or "")
                node_id = str(entry.get("node_id") or "")
                ctx_key = str(entry.get("context_key") or "")
                if parent_sid:
                    map_key = (parent_sid, node_id, ctx_key)
                    child_map[map_key] = sid
                    parent_children.setdefault(parent_sid, set()).add(sid)
                # [AutoC 2026-06-09] Why: /v1/inbound dispatch uses
                # get_or_create_session (conversation_map lookup) to find
                # existing agent sessions. After restart, accumulate child
                # sessions were excluded from conversation_map, causing
                # duplicate session creation. How: let accumulate child
                # sessions fall through to sessions/conv_map registration.
                # Purpose: persistent nodes (scout, smith) are singleton
                # after restart.
                _ctx_mode = str(entry.get("context_mode") or "").strip()
                if _ctx_mode != "accumulate":
                    continue  # fresh/fork child sessions 不加入 sessions/conv_map

            try:
                created_str = entry.get("created_at")
                created_at = (
                    datetime.fromisoformat(created_str)
                    if isinstance(created_str, str)
                    else _now()
                )
                updated_str = entry.get("updated_at")
                updated_at = (
                    datetime.fromisoformat(updated_str)
                    if isinstance(updated_str, str) and updated_str
                    else created_at
                )
                info = _session_info_from_entry(sid, entry, created_at, updated_at)
                sessions[info.session_id] = info
                if info.conversation_key:
                    conv_map[info.conversation_key] = info.session_id
            except Exception as exc:
                logger.warning("sessions.json: bad entry %s (%s); skipping", sid, exc)

        logger.info(
            "sessions.json: loaded %d active sessions, %d child sessions (%d total entries)",
            len(sessions),
            len(child_map),
            len(self._registry),
        )
        return sessions, conv_map, child_map, parent_children

    # ------------------------------------------------------------------ #
    #  写入接口（调用方须持有 _lock）
    # ------------------------------------------------------------------ #

    def on_session_created(self, info: SessionInfo) -> None:
        """持久化一个新创建的 session。"""
        self._registry[info.session_id] = _session_info_to_entry(info)
        try:
            self._flush(raise_errors=True)
        except Exception:
            self._registry.pop(info.session_id, None)
            raise

    def member_ancestor(self, sid: str) -> str:
        """Nearest durable member session, including descendants such as workers."""
        seen = set()
        while sid and sid not in seen:
            if self.is_member(sid):
                return sid
            seen.add(sid)
            sid = self._registry.get(sid, {}).get('parent_session_id', '')
        return ''

    def is_member(self, sid: str) -> bool:
        return self._registry.get(sid, {}).get("member_session") is True

    def register_member(self, info: SessionInfo, parent_sid: str, context_key: str) -> None:
        """Persist the full session and child binding in a single registry write."""
        sid = info.session_id
        if sid in self._registry:
            raise ValueError("member session identity conflict")
        self._registry[sid] = {
            **_session_info_to_entry(info), "parent_session_id": parent_sid,
            "is_child": True, "member_session": True, "node_id": info.entry_node_id,
            "context_mode": "accumulate", "context_key": context_key,
            "last_active_at": info.created_at.isoformat(),
        }
        try:
            self._flush(raise_errors=True)
        except Exception:
            self._registry.pop(sid, None)
            raise

    @staticmethod
    def _worker_override(value: dict[str, Any]) -> dict[str, Any]:
        mode = value.get("mode") if isinstance(value, dict) else None
        workers = value.get("workers", []) if isinstance(value, dict) else None
        if (mode not in ("inherit", "custom", "disabled") or not isinstance(workers, list)
                or any(not isinstance(w, str) or not w for w in workers)):
            raise ValueError("无效的远程设备配置。")
        return {"mode": mode, "workers": list(dict.fromkeys(workers)) if mode == "custom" else []}

    def remote_worker_override(self, session_id: str) -> dict[str, Any]:
        # The registry is authoritative; malformed stored policy must not broaden access.
        value = self._registry[session_id].get("remote_worker_override", {"mode": "inherit"})
        return self._worker_override(value)

    def update_remote_worker_override(self, session_id: str, override: dict[str, Any]) -> None:
        value = self._worker_override(override)
        old = self._registry[session_id]
        entry = dict(old)
        if value["mode"] == "inherit":
            entry.pop("remote_worker_override", None)
        else:
            entry["remote_worker_override"] = value
        self._registry[session_id] = entry
        try:
            self._flush(raise_errors=True)
        except Exception:
            self._registry[session_id] = old
            raise

    def update_provider_override(self, session_id: str, provider_override: dict[str, Any]) -> None:
        """更新 session 的 provider_override 并落盘。"""
        entry = self._registry.get(session_id)
        if entry is not None:
            # [AutoC 2026-06-01] Why: provider_override changes are requested after
            # session creation through admin APIs. How: replace only this field in
            # the in-memory registry and flush atomically. Purpose: preserve all
            # other session metadata while making the override durable.
            entry["provider_override"] = dict(provider_override or {})
            self._flush()

    def update_approval_rules(self, session_id: str, rules: dict[str, Any] | None) -> None:
        entry = self._registry.get(session_id)
        if entry is not None:
            old = entry.get("approval_rules")
            entry["approval_rules"] = rules
            try:
                self._flush(raise_errors=True)
            except Exception:
                entry["approval_rules"] = old
                raise

    def update_workspace(self, session_id: str, workspace: dict[str, Any]) -> None:
        """更新 session 的 workspace 并落盘。"""
        entry = self._registry.get(session_id)
        if entry is not None:
            previous = entry.get("workspace")
            entry["workspace"] = dict(workspace or {})
            try:
                self._flush(raise_errors=True)
            except Exception:
                entry["workspace"] = previous
                raise

    def update_title(self, info: SessionInfo, title: str, source: str) -> None:
        """Commit metadata without changing chat activity or dropping registry-only fields."""
        previous = self._registry[info.session_id]
        revision = str(int(info.title_revision) + 1)
        self._registry[info.session_id] = {**previous, 'title': title, 'title_source': source,
                                           'title_revision': revision}
        try:
            self._flush(raise_errors=True)
        except Exception:
            self._registry[info.session_id] = previous
            raise
        info.title, info.title_source, info.title_revision = title, source, revision

    def update_entry_node(self, session_id: str, entry_node_id: str) -> None:
        """更新 session 的入口节点并落盘。"""
        entry = self._registry[session_id]
        previous = entry.get("entry_node_id", "")
        entry["entry_node_id"] = entry_node_id
        try:
            self._flush(raise_errors=True)
        except Exception:
            entry["entry_node_id"] = previous
            raise

    def on_session_reset(self, session_id: str) -> None:
        """将 session 标记为已重置。"""
        entry = self._registry.get(session_id)
        if entry is not None:
            entry["reset"] = True
            entry.pop("notification", None)
            self._flush()

    def remove_session(self, session_id: str) -> None:
        """从 sessions.json 中物理删除一个 session 条目。

        [AutoC 2026-05-30] Why: branch 和 fresh/fork child session 完成后只标记 reset
        不删除，导致 sessions.json 无限膨胀（18000+ 条目）。
        How: 从 registry 中 pop 并 flush。
        Purpose: 立即释放已完成 branch 和已过期 child 的注册记录。
        """
        if session_id in self._registry:
            self._registry.pop(session_id)
            self._flush()

    def remove_sessions(self, session_ids: list[str] | set[str]) -> int:
        """批量删除会话记录，仅在实际删除后落盘一次。"""
        removed = 0
        for session_id in session_ids:
            if session_id in self._registry:
                del self._registry[session_id]
                removed += 1
        if removed:
            self._flush()
        return removed

    def on_child_session_created(
        self,
        child_session_id: str,
        parent_session_id: str,
        node_id: str,
        context_key: str,
    ) -> None:
        """持久化一个新创建的 child session。

        Child Session 隔离（Phase A）：将 child session 信息写入 sessions.json，
        包含 is_child、parent_session_id、node_id、context_key 等字段，
        供 load() 时重建 child_session_map。
        """
        now_str = _now().isoformat()
        # Inherit parent's conversation_key so child tasks can resolve
        # the originating channel (e.g. for approval UI routing).
        parent_info = self._registry.get(parent_session_id)
        parent_conv_key = parent_info.get("conversation_key", "") if parent_info else ""
        self._registry[child_session_id] = {
            "session_id": child_session_id,
            "channel": "internal",
            "conversation_key": parent_conv_key,
            "created_at": now_str,
            "reset": False,
            "is_child": True,
            "parent_session_id": parent_session_id,
            "node_id": node_id,
            "context_key": context_key,
            # [AutoC 2026-05-30] Why: stale cleanup must distinguish fresh/fork
            # children from accumulate children. How: persist a placeholder here
            # and let the caller set the concrete context_mode immediately after
            # creation. Purpose: 24h TTL cleanup can skip accumulate sessions.
            "context_mode": "",
            "last_active_at": now_str,
        }
        self._flush()

    def touch_updated_at(self, session_id: str, updated_at: datetime) -> None:
        """Sync updated_at into the registry (no immediate flush).

        [AutoC 2026-06-04] Why: _apply_inbound/outbound_message sets
        si.updated_at in memory, but the registry dict is never refreshed,
        so sessions.json keeps updated_at=None. On restart, load() falls back
        to created_at and sidebar ordering is stuck at creation time.
        How: update the registry entry in memory; periodic _flush persists it.
        Purpose: updated_at survives restarts without per-message disk writes.
        """
        entry = self._registry.get(session_id)
        if entry is not None and not entry.get("is_child") and not entry.get("reset"):
            entry["updated_at"] = updated_at.isoformat()

    def update_last_active(self, child_session_id: str) -> None:
        """更新 child session 的 last_active_at 时间戳。

        Child Session 隔离（Phase A）：在 child session 被 accumulate 模式复用时，
        以及子 task 创建/完成时调用，用于 TTL 过期判定。
        """
        entry = self._registry.get(child_session_id)
        if entry is not None and entry.get("is_child"):
            entry["last_active_at"] = _now().isoformat()
            self._flush()

    # ------------------------------------------------------------------ #
    #  内部：原子写入
    # ------------------------------------------------------------------ #

    def _flush(self, *, raise_errors: bool = False) -> None:
        """将内存 registry 原子写入 sessions.json。

        策略：先写临时文件，再 os.replace 覆盖目标文件。
        即使写入过程中进程崩溃，也不会损坏已有文件。
        """
        self._path.parent.mkdir(parents=True, exist_ok=True)
        (self._path.parent / "temp").mkdir(parents=True, exist_ok=True)
        tmp_path: str | None = None
        try:
            fd, tmp_path = tempfile.mkstemp(
                dir=str(self._path.parent / "temp"),
                prefix=".sessions_",
                suffix=".tmp",
            )
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._registry, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.replace(tmp_path, str(self._path))
            tmp_path = None  # rename 成功，不需要清理
        except Exception as exc:
            logger.error("sessions.json: atomic write failed: %s", exc)
            if raise_errors:
                raise
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
