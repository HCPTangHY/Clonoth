"""Web 会话操作：注册重试、分叉、截断和工作区分组。"""
from __future__ import annotations

from typing import Any

PLUGIN_META = {
    "handler_class": "SessionActionsPlugin",
    "hook_points": [],
    "priority": 100,
    "wants_context": True,
    "description": "消息重试、对话分叉与截断、侧栏工作区分组和组内新建会话",
    "web": {"slots": [
        {"slot_id": "session_actions.workspace_groups", "slot": "sidebar_grouping", "script": {"file": "web/workspace_groups.js"}},
        {"slot_id": "session_actions.fork", "slot": "message_actions", "script": {"file": "web/fork.js"}},
        {"slot_id": "session_actions.truncate", "slot": "message_actions", "script": {"file": "web/truncate.js"}},
    ]},
    "author": "core",
}


class SessionActionsPlugin:
    """Register authenticated history and workspace actions on the supervisor routes face."""

    name = "session_actions"
    priority = 100

    def __init__(self, ctx: Any = None) -> None:
        routes = getattr(getattr(ctx, "contributions", None), "get", lambda _n: None)("routes")
        if routes is None:
            return  # engine process: no HTTP surface

        from fastapi import APIRouter, Depends
        from supervisor.admin_api import require_admin_token
        from .history import edit_history
        from .retry import retry_session_inbound
        from .workspace import new_in_workspace

        router = APIRouter(dependencies=[Depends(require_admin_token)])
        router.add_api_route(
            "/{session_id}/retry",
            retry_session_inbound,
            methods=["POST"],
        )
        router.add_api_route('/{session_id}/new-in-workspace', new_in_workspace, methods=['POST'])
        router.add_api_route('/{session_id}/history/{operation}', edit_history, methods=['POST'])
        routes.register(router, mount="sessions", description="消息重试与会话历史操作")
