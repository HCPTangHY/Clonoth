"""Shared Table tools in Engine, one service in the Supervisor."""
from __future__ import annotations

from pathlib import Path

import yaml

from .tools import TOOLS

# Keep the node in the built-in lookup directory as well as registering it:
# a restarted Engine can receive a member task before its first plugin scan.
_NODE = Path(__file__).resolve().parents[1] / 'nodes' / 'agent_table.member.yaml'

PLUGIN_META = {
    "handler_class": "AgentTablePlugin",
    "wants_context": True,
    "hook_points": [],
    "description": "平级成员的聊天、共享待办和成果协作",
    "author": "core",
    "tools": TOOLS,
    "nodes": [yaml.safe_load(_NODE.read_text(encoding='utf-8'))],
}


class AgentTablePlugin:
    name = "agent_table"

    def __init__(self, ctx=None):
        self.service = None
        if ctx is None:
            return
        runtime = ctx.contributions.get("execution")
        routes = ctx.contributions.get("routes")
        if runtime is None or routes is None:
            return

        from .routes import make_router
        from .service import TableService

        self.service = TableService(runtime, runtime.workspace_root)
        try:
            routes.register(make_router(runtime, self.service), description="Table 会话协作工具")
        except Exception:
            self.service.close()
            raise

    def teardown(self):
        if self.service is not None:
            self.service.close()
