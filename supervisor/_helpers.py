"""Supervisor 内部共享工具函数与数据类。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class SessionInfo:
    session_id: str
    channel: str
    conversation_key: str
    created_at: datetime
    updated_at: datetime
    # Empty until a client selects an entry. Only an explicit switch can replace it.
    entry_node_id: str = ""
    # [AutoC 2026-06-01] Why: a running conversation may need provider/model
    # selection that outlives one engine task but should not edit node YAML or
    # global config. How: store a per-session override dict on SessionInfo with a
    # default empty factory. Purpose: supervisor can persist and expose session
    # provider choices while old constructor call sites keep working.
    provider_override: dict = field(default_factory=dict)
    approval_rules: dict | None = None
    # [AutoC 2026-08-10] Why: set_workspace must persist across turns and restarts.
    # How: store {name, path} on SessionInfo beside provider_override, mirrored to
    # sessions.json. Purpose: every task in the session resolves the same active
    # workspace without re-calling set_workspace.
    workspace: dict = field(default_factory=dict)
    # Missing source means a legacy session. Never infer eligibility from an empty title.
    title: str = ""
    title_source: str = ""
    title_revision: str = "0"

    def title_fields(self) -> dict[str, str]:
        return {"title": self.title, "title_source": self.title_source, "title_revision": self.title_revision}
