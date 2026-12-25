"""Authenticated Web controls and execution-scoped tools share the Table service."""
from __future__ import annotations

import hashlib
import json

from fastapi import APIRouter, Depends, HTTPException

from engine.inference.pseudo_tools import is_tool_action_allowed
from engine.node import load_node
from supervisor.admin_api import require_admin_token

from .tools import TOOLS
from .web_api import register_web_routes

_SPECS = {spec["name"]: spec for spec in TOOLS}


def _permitted(node, tool, args):
    if node is None:
        return False
    access = node.tool_access
    if access.mode != "all" and not (
        access.mode == "allowlist" and any(rule.partition(":")[0].strip() == tool for rule in access.allow)
    ):
        return False
    if tool == "spawn_table":
        # Delegating to a team must not bypass a node's worker restriction.
        controls = node.control_tools
        if controls != "all" and not (isinstance(controls, list) and "spawn_worker" in controls):
            return False
        if not is_tool_action_allowed(node, "spawn_worker"):
            return False
    return is_tool_action_allowed(node, tool, args, _SPECS[tool])


def make_router(runtime, service):
    router = APIRouter(dependencies=[Depends(require_admin_token)])
    register_web_routes(router, service)

    @router.post('/usage')
    def usage(args: dict, task_id: str, worker_id: str, generation: int, execution_id: str):
        # Derive member and task identity from the live claim.
        with runtime.transaction():
            try:
                actor = runtime.task_info(task_id, worker_id, generation, execution_id)
                sid = runtime.state._session_store.member_ancestor(actor['runtime_session_id'])
                if not sid:
                    raise HTTPException(403, 'not a member execution')
                service.record_usage(sid, task_id, args)
                return {'ok': True}
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from None

    @router.post("/tools/{tool}")
    def operate(tool: str, args: dict, task_id: str, worker_id: str, generation: int,
                execution_id: str, tool_call_id: str):
        if tool not in _SPECS:
            raise HTTPException(404, "unknown Table tool")
        if not all(v.strip() for v in (task_id, worker_id, execution_id, tool_call_id)):
            raise HTTPException(422, "missing execution or tool call identity")
        schema = _SPECS[tool]["input_schema"]
        if args.keys() - schema["properties"].keys():
            raise HTTPException(422, "unknown tool argument")
        args = {k: v for k, v in args.items() if v is not None}
        if set(schema["required"]) - args.keys():
            raise HTTPException(422, "missing required tool argument")
        if "action_field" in _SPECS[tool] and args["action"] not in schema["properties"]["action"]["enum"]:
            raise HTTPException(422, "unknown tool action")
        key = json.dumps([task_id, tool, tool_call_id]).encode()
        request_id = hashlib.sha256(key).hexdigest()
        with runtime.transaction():
            try:
                actor = runtime.task_info(task_id, worker_id, generation, execution_id)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from None
            node = load_node(runtime.workspace_root, actor["node_id"])
            if actor["is_system_task"] or not _permitted(node, tool, args):
                raise HTTPException(403, "task cannot use this Table tool")
            try:
                return service.operate(actor, tool, args, request_id)
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None

    return router
