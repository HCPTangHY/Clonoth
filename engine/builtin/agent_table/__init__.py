"""Shared Table tools in Engine, one service in the Supervisor."""
from __future__ import annotations

import logging
from pathlib import Path

import httpx
import yaml

from .tools import TOOLS

# Keep the node in the built-in lookup directory as well as registering it:
# a restarted Engine can receive a member task before its first plugin scan.
_NODE = Path(__file__).resolve().parents[1] / 'nodes' / 'agent_table.member.yaml'

PLUGIN_META = {
    "handler_class": "AgentTablePlugin",
    "wants_context": True,
    "hook_points": [("after_llm_call", "account")],
    "priority": -110,  # Observe the accepted provider response after fallback.
    "description": "平级成员的聊天、共享待办和成果协作",
    "author": "core",
    "web": {
        "panels": [{"id": "team", "slot": "right", "title": "团队协作", "standalone": False,
                    "entry": "/v1/plugins/agent_table/web/table.html"}],
        "styles": {"file": "web/groups.css"},
        "slots": [
            {"slot_id": "agent_table.history", "slot": "header_actions",
             "script": {"file": "web/history.js"}},
            {"slot_id": "agent_table.groups", "slot": "child_session_groups",
             "script": {"file": "web/groups.js"}},
            *[{"slot_id": f"agent_table.{tool}", "slot": f"tool_card_content:{tool}",
               "script": {"file": "web/card.js"}} for tool in ("spawn_table", "manage_table")],
        ],
    },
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

        from engine.faces.routes import static_router
        from fastapi import APIRouter
        from .routes import make_router
        from .service import TableService

        self.service = TableService(runtime, runtime.workspace_root)
        try:
            routes.register(make_router(runtime, self.service), description="Table 会话协作工具")
            client = APIRouter()
            client.include_router(static_router(Path(__file__).parent / 'web'), prefix='/web')
            routes.register(client, description="Table 协作面板（需鉴权）")
        except Exception:
            self.service.close()
            raise

    async def account(self, ctx):
        """Usage is observational: a missing report must not stop a member."""
        run = ctx.rctx
        if not (getattr(run, 'task_context', None) or {}).get('member_session'):
            return
        usage = getattr(ctx.response, 'usage', None)
        if not usage:
            return
        params = dict(task_id=run.task_id, worker_id=run.worker_id,
                      generation=run.session_generation, execution_id=run.execution_id)
        try:
            response = await run.http.post(
                f'{run.supervisor_url}/v1/plugins/agent_table/usage', params=params,
                json={'request_id': run.current_llm_request_id, 'usage': usage}, timeout=5.0,
            )
            response.raise_for_status()
        except (httpx.HTTPError, ValueError):
            logging.getLogger(__name__).warning('Table usage report failed for task %s', run.task_id)

    def teardown(self):
        if self.service is not None:
            self.service.close()
