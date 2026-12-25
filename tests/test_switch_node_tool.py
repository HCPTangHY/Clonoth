"""Optional switch_node script contract, using only local fixtures."""
import asyncio
import json
from pathlib import Path
import runpy
import socket
import subprocess
import sys
from types import SimpleNamespace

import httpx
import pytest
import uvicorn

from supervisor import admin_api
from supervisor.api import create_app
from supervisor.config_store import ConfigStore
from test_goal_integration import case
from toolbox.registry import ToolRegistry, _extract_tool_spec


SCRIPT = Path(__file__).resolve().parents[1] / 'tools/switch_node.py.disabled'
switch = runpy.run_path(str(SCRIPT))['switch']


def test_disabled_script_contract(tmp_path):
    spec, timeout = _extract_tool_spec(SCRIPT)
    assert spec['name'] == 'switch_node' and timeout
    assert spec['input_schema']['required'] == ['target']
    proc = subprocess.run([sys.executable, '-B', str(SCRIPT)], input='{"target":" "}',
                          env={'CLONOTH_ADMIN_TOKEN': 'offline', 'TMPDIR': str(tmp_path)}, cwd=tmp_path,
                          capture_output=True, text=True, timeout=10)
    reply = json.loads(proc.stdout)
    assert proc.returncode and reply['ok'] is False and 'target' in reply['data']['result']
    for args in ({}, {'target': 3}, {'target': 'main', 'session_id': 'other'}):
        with pytest.raises(ValueError, match='target'):
            switch(None, args)


@pytest.mark.parametrize('branch', [False, True])
def test_switch_current_root_without_stopping_it(case, monkeypatch, branch):
    (case.root / 'config/nodes/coder.yaml').write_text('id: coder\ntype: ai\n', encoding='utf8')
    monkeypatch.setattr(admin_api, '_admin_token', 'offline')
    monkeypatch.setattr(admin_api, '_web_auth', None)
    app = create_app(state=case.state, process_manager=None, config_store=ConfigStore(path=case.root / 'data/config.yaml'))
    calls = []

    @app.middleware('http')
    async def record(request, call_next):
        calls.append((request.method, request.url.path))
        return await call_next(request)

    tools = case.root / 'tools'
    tools.mkdir(exist_ok=True)
    disabled = tools / SCRIPT.name
    disabled.write_bytes(SCRIPT.read_bytes())
    monkeypatch.setattr(sys, 'path', list(sys.path))
    registry = ToolRegistry(workspace_root=case.root, tools_dir=tools)
    assert not registry.get_spec('switch_node')
    disabled.rename(tools / 'switch_node.py')
    registry.reload()
    assert registry.get_spec('switch_node')['pure'] is False
    monkeypatch.delenv('CLONOTH_ADMIN_TOKEN', raising=False)  # use the fixture's local token file

    async def run():
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            url = f'http://127.0.0.1:{sock.getsockname()[1]}'
            srv = uvicorn.Server(uvicorn.Config(app, log_config=None, access_log=False, lifespan='off'))
            serving = asyncio.create_task(srv.serve(sockets=[sock]))
            try:
                async with asyncio.timeout(10):
                    while not srv.started:
                        await asyncio.sleep(.01)
                async with httpx.AsyncClient(base_url=url, headers={'Authorization': 'Bearer offline'}, trust_env=False) as client:
                    body = {'channel': 'discord_guild' if branch else 'discord_dm', 'conversation_key': 'discord:123',
                            'text': 'switch', 'entry_node_id': 'main', 'use_branch': branch}
                    sid = (await client.post('/v1/inbound', json=body)).raise_for_status().json()['session_id']
                    task = case.state.assign_next_task(worker_id='offline')
                    runtime = task['session_id']
                    assert (runtime != sid) is branch
                    ctx = SimpleNamespace(session_id=runtime, task_id=task['task_id'], supervisor_url=url,
                                          workspace_root=case.root)
                    calls.clear()
                    reply = await registry._tool_funcs['switch_node']({'target': ' coder '}, ctx)
                    assert reply['ok'] and 'coder' in reply['data']['result'], reply
                    assert calls == [('GET', f'/v1/sessions/{runtime}/running_tasks'),
                                     ('GET', f'/v1/sessions/{sid}/events'),
                                     ('POST', f'/v1/sessions/{runtime}/switch_node'),
                                     ('GET', f'/v1/sessions/{runtime}/active_node')]
                    assert case.state.sessions[sid].entry_node_id == 'coder'
                    assert case.state.sessions[case.sid].entry_node_id == 'main'
                    assert case.state.tasks[task['task_id']].status.value == 'running'
                    if branch:
                        # Detached dispatch creates a root-shaped task with no caller ID.
                        child_body = dict(body, conversation_key='agent:main:123', dispatch_origin={
                            'parent_session_id': sid, 'origin_task_id': task['task_id'],
                            'origin_execution_id': task['execution_id'],
                        })
                        (await client.post('/v1/inbound', json=child_body)).raise_for_status()
                        child = case.state.assign_next_task(worker_id='child')
                        ctx.session_id, ctx.task_id = child['session_id'], child['task_id']
                        calls.clear()
                        denied = await registry._tool_funcs['switch_node']({'target': 'main'}, ctx)
                        assert denied['ok'] is False and calls and all(m == 'GET' for m, _ in calls)
                        assert case.state.sessions[sid].entry_node_id == 'coder'
                    (await client.post('/v1/inbound', json=body)).raise_for_status()
                    assert list(case.state.tasks.values())[-1].node_id == 'coder'
            finally:
                srv.should_exit = True
                await serving
    asyncio.run(run())


@pytest.mark.parametrize('task, payload', [
    ({'caller_task_id': 'other'}, {}), ({'node_id': 'system.helper'}, {}),
    ({'is_user_entry': False}, {}), ({'task_id': 'other'}, {}),
    ({}, {'dispatch_origin': {'parent_session_id': 'parent'}}), ({}, {'schedule_id': 'job'}),
])
def test_no_switch_from_children_or_system_tasks(monkeypatch, task, payload):
    monkeypatch.setenv('CLONOTH_TASK_ID', 't')
    monkeypatch.setenv('CLONOTH_SESSION_ID', 's')
    def respond(request):
        assert request.method == 'GET'
        if request.url.path.endswith('/running_tasks'):
            return httpx.Response(200, json={'tasks': [{'task_id': 't', 'node_id': 'main', 'status': 'running',
                            'is_user_entry': True, 'branch_session_id': '', 'source_inbound_seq': 7, **task}]})
        return httpx.Response(200, json=[{'type': 'inbound_message', 'session_id': 's', 'seq': 7, 'payload': payload}])
    with httpx.Client(base_url='http://offline', transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(ValueError):
            switch(client, {'target': 'coder'})
