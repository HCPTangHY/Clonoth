"""Offline Engine tools -> authenticated ASGI -> live execution, with a recording Table service."""
import asyncio
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from engine.builtin import agent_table
from engine.context import EngineContext
from engine.faces.nodes import PluginNodesFace
from engine.faces.routes import PluginRoutesFace
from engine.hooks.loader import _resolve_client_assets, register_meta_handler
from engine.hooks.registry import HookRegistry
from engine.inference.pseudo_tools import build_node_tool_specs
from engine.node import load_node
from supervisor import admin_api
from supervisor.eventlog import EventLog
from supervisor.state import SupervisorState
from toolbox.registry import ToolRegistry


@pytest.fixture
def table(tmp_path, monkeypatch):
    monkeypatch.setattr(admin_api, "_admin_token", "local-table-test")
    monkeypatch.setattr(admin_api, "_web_auth", None)
    nodes = tmp_path / "config" / "nodes"
    nodes.mkdir(parents=True)
    config = nodes / "main.yaml"
    config.write_text("type: ai\ntool_access: all\n")
    with patch("supervisor.state.auto_discover_and_register", return_value={}), \
            patch("engine.hooks.loader.load_external_plugins", return_value=0):
        state = SupervisorState(workspace_root=tmp_path, policy=SimpleNamespace(),
                                eventlog=EventLog(tmp_path / "data/events.jsonl", run_id="table"))
    runtime = state.execution_runtime
    sid = state.get_or_create_session(channel="web", conversation_key="web:test", entry_node_id="main")
    tid = runtime.submit_input(sid, "work", "first")["task_id"]
    claim = state.assign_next_task(worker_id="engine")
    assert claim["task_id"] == tid
    task = state.tasks[tid]
    auth = dict(task_id=tid, worker_id="engine", generation=task.session_generation,
                execution_id=claim["execution_id"], tool_call_id="call-1")
    hooks = HookRegistry()
    ctx = EngineContext(hooks=hooks)
    tools = ToolRegistry(workspace_root=tmp_path, tools_dir=tmp_path / "tools")
    routes = PluginRoutesFace()
    ctx.contributions.mount("tools", tools)
    ctx.contributions.mount("nodes", PluginNodesFace())
    ctx.contributions.mount("routes", routes)
    ctx.contributions.mount("execution", runtime)
    service = Mock()
    service.operate.return_value = {"id": "table_1"}
    factory = Mock(return_value=service)
    monkeypatch.setattr('engine.builtin.agent_table.service.TableService', factory)
    register_meta_handler(hooks, agent_table, agent_table.PLUGIN_META, ledger_name="agent_table",
                          context=ctx, tool_registry=tools)
    factory.assert_called_once_with(runtime, tmp_path)
    app = FastAPI()
    routes.attach(app)
    try:
        with TestClient(app) as client:
            yield SimpleNamespace(app=app, tools=tools, auth=auth, config=config, service=service,
                                  task=task, root=tmp_path, client=client, sid=sid)
    finally:
        hooks.unload_plugin("agent_table")
        service.close.assert_called_once_with()
        assert not routes.list_routes("agent_table")
        assert not any(spec["name"] == "spawn_table" for spec in tools.list_specs())


HEADER = {"Authorization": "Bearer local-table-test"}
BASE = "/v1/plugins/agent_table/tools/"


def test_table_web_manifest_and_panel(table):
    meta = {'web': deepcopy(agent_table.PLUGIN_META['web'])}
    _resolve_client_assets(Path(agent_table.__file__).parent, meta)
    web = meta['web']
    scripts = {slot['slot']: slot['script'] for slot in web['slots']}
    assert {'child_session_groups', 'header_actions', 'tool_card_content:spawn_table',
            'tool_card_content:manage_table'} <= scripts.keys()
    assert all('export default' in script for script in scripts.values())
    panel, = web['panels']
    assert panel['slot'] == 'right' and 'plugin:agent_table:' + panel['id'] in scripts['child_session_groups']
    response = table.client.get(panel['entry'], headers=HEADER)
    assert response.status_code == 200 and '__CLONOTH_PANEL__' in response.text
    assert table.client.get('/v1/plugins/agent_table/tables', params={'session_id': table.sid}).status_code == 401


def test_member_tools_and_post(table):
    node = load_node(table.root, "agent_table.member")
    assert node.persistent
    allowed, specs = build_node_tool_specs(node=node, registry=table.tools)
    assert {"table_read", "table_post", "table_todo", "table_result", "spawn_table", "manage_table"} <= allowed
    functions = {s["function"]["name"]: s["function"] for s in specs}
    assert "spawn_worker" in functions
    assert functions["spawn_table"]["parameters"]["required"] == ["objective"]
    assert functions["table_read"]["parameters"]["required"] == []

    async def send():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=table.app),
                                     base_url="http://offline", headers=HEADER) as http:
            ctx = SimpleNamespace(http=http, supervisor_url="http://offline", **table.auth)
            ctx.session_generation = ctx.generation
            post = next(t["func"] for t in agent_table.PLUGIN_META["tools"] if t["name"] == "table_post")
            for call_id in ("one", "one", "two"):
                ctx.tool_call_id = call_id
                res = await post({"text": "hello", "mentions": ["B"]}, ctx)
                assert res["ok"] and json.loads(res["data"]["result"]) == {"id": "table_1"}

    asyncio.run(send())
    calls = table.service.operate.call_args_list
    actor, tool, args, request_id = calls[0].args
    assert actor["session_id"] == table.sid
    assert actor["runtime_session_id"] == table.task.session_id != table.sid
    assert tool == "table_post" and args == {"text": "hello", "mentions": ["B"]}
    assert request_id == calls[1].args[-1] != calls[2].args[-1]


def test_all_keys_present_with_nullable_optional_fields(table):
    node = load_node(table.root, 'agent_table.member')
    _, specs = build_node_tool_specs(node=node, registry=table.tools)
    schemas = {s['function']['name']: s['function']['parameters'] for s in specs}
    member = schemas['spawn_table']['properties']['members']['items']['properties']
    assert member['name']['type'] == 'string'
    assert member['node']['type'] == ['string', 'null']
    for tool in agent_table.PLUGIN_META['tools']:
        schema = schemas[tool['name']]
        for field, prop in schema['properties'].items():
            if field in schema['required']:
                assert prop['type'] == 'string'
            else:
                assert 'null' in prop['type']
                assert 'enum' not in prop or None in prop['enum']
    for tool, args in [('spawn_table', {'objective': None}), ('table_todo', {'action': None})]:
        response = table.client.post(BASE + tool, params=table.auth, headers=HEADER, json=args)
        assert response.status_code == 422


def test_result_patch_preserves_unread_count(table):
    table.service.operate.return_value = {'revision': 2, 'text': 'long document', 'unread': 3}

    async def send():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=table.app),
                                     base_url='http://offline', headers=HEADER) as http:
            ctx = SimpleNamespace(http=http, supervisor_url='http://offline', **table.auth)
            ctx.session_generation = ctx.generation
            edit = next(t['func'] for t in agent_table.PLUGIN_META['tools'] if t['name'] == 'table_result')
            response = await edit({'append': 'new text', 'revision': 1}, ctx)
            assert response['ok']
            assert json.loads(response['data']['result']) == {'revision': 2, 'unread': 3}

    asyncio.run(send())


def test_requires_real_execution_and_task_permissions(table):
    path = BASE + "table_read"
    assert table.client.post(path, params=table.auth, json={}).status_code == 401
    table.client.headers.update(HEADER)
    for key, value in [("worker_id", "other"), ("execution_id", "stale"), ("generation", 99)]:
        assert table.client.post(path, params={**table.auth, key: value}, json={}).status_code == 409
    assert table.client.post(path, params=table.auth, json={"session_id": "other"}).status_code == 422
    table.task.input["_system_task"] = True
    assert table.client.post(path, params=table.auth, json={}).status_code == 403
    table.task.input.pop("_system_task")
    table.config.write_text("type: ai\ntool_access: {mode: all, deny: [table_read, spawn_worker]}\n")
    assert table.client.post(path, params=table.auth, json={}).status_code == 403
    for deny in ("tool_access: {mode: all, deny: [spawn_worker]}",
                 "tool_access: all\ncontrol_tools: [finish]", "tool_access: none"):
        table.config.write_text("type: ai\n" + deny + "\n")
        assert table.client.post(BASE + "spawn_table", params=table.auth, json={"objective": "x"}).status_code == 403
    table.service.operate.assert_not_called()


def test_action_rules_and_service_errors(table):
    table.client.headers.update(HEADER)
    table.config.write_text('type: ai\ntool_access: {mode: allowlist, allow: ["table_todo:list,claim"], deny: ["table_todo:claim"]}\n')
    path = BASE + "table_todo"
    for action in ("claim", "create"):
        assert table.client.post(path, params=table.auth, json={"action": action}).status_code == 403
    table.service.operate.assert_not_called()
    for error, status in [(PermissionError("no membership"), 403), (ValueError("invalid"), 422)]:
        table.service.operate.side_effect = error
        assert table.client.post(path, params=table.auth, json={"action": "list"}).status_code == status
