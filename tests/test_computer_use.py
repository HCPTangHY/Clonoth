"""Exercise discovery, active execution checks and actual WebSocket routing with dummy devices."""
import asyncio
import base64
import hashlib
import io
import json
import shutil
import socket
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
import uvicorn
import yaml

from engine.inference.pseudo_tools import build_node_tool_specs
from engine.node import load_node
from plugins.computer_use.worker import __main__ as device
from supervisor import admin_api
from supervisor.api import create_app
from supervisor.config_store import ConfigStore
from supervisor.eventlog import EventLog
from supervisor.state import SupervisorState
from toolbox.registry import ToolRegistry
from toolbox.remote_runtime import call_remote_tool, remote_scope

ROOT = Path(__file__).resolve().parents[1]
API = '/v1/plugins/computer_use/'
SHOT = 'remote_computer_screenshot'
CLICK = 'remote_computer_mouse_click'


@pytest.fixture
def case(tmp_path, monkeypatch, request):
    monkeypatch.setattr(admin_api, '_admin_token', 'cu-test-admin')
    monkeypatch.setattr(admin_api, '_web_auth', None)
    shutil.copytree(ROOT / 'plugins/computer_use', tmp_path / 'plugins/computer_use')
    shutil.copytree(ROOT / 'config/nodes', tmp_path / 'config/nodes')
    state = SupervisorState(workspace_root=tmp_path, eventlog=EventLog(tmp_path / 'data/events.jsonl', run_id='cu'),
                            policy=SimpleNamespace())
    state._default_entry_node = lambda: getattr(request, 'param', 'bootstrap.executor')
    svc = state.remote_workers.policies['computer']
    cfg = {'workers': {'test': {'token_sha256': hashlib.sha256(b'test').hexdigest(), 'namespaces': ['computer']}}}
    svc.broker.config_path.write_text(yaml.safe_dump(cfg), encoding='utf-8')
    app = create_app(state=state, process_manager=None, config_store=ConfigStore(path=tmp_path / 'data/config.yaml'))
    sid = state.get_or_create_session(channel='web', conversation_key='web:test')
    tid = state.execution_runtime.submit_input(sid, 'work', 'first')['task_id']
    assert state.assign_next_task(worker_id='engine')['task_id'] == tid
    yield SimpleNamespace(state=state, app=app, service=svc, root=tmp_path, sid=sid, task=state.tasks[tid])
    svc.close()


def context(task, http):
    return SimpleNamespace(task_id=task.task_id, session_id=task.session_id, worker_id=task.worker_id,
                           parent_session_id=task.input.get('parent_session_id'), session_generation=task.session_generation,
                           execution_id=task.execution_id, supervisor_url=str(http.base_url).rstrip('/'), http=http)


async def eventually(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(.01)


@pytest.mark.parametrize('tool_mode', ['json', 'native', 'fake-native'])
@pytest.mark.parametrize('mode', ['ordinary', 'ungranted', 'observe', 'control', 'system'])
def test_run_ai_node_builds_real_loop_state(tmp_path, monkeypatch, mode, tool_mode):
    """Exercise both sides of the entry/factory contract, stopping before model I/O."""
    from engine.hooks.registry import HookRegistry
    from engine.inference import ai_step
    from toolbox import remote_runtime

    node = load_node(ROOT, 'bootstrap.executor')
    node.tool_mode = tool_mode
    scope = {SHOT: 'grant'} if mode in {'observe', 'control'} else {}
    if mode == 'control':
        scope[CLICK] = 'grant'
    registry = ToolRegistry(workspace_root=tmp_path, tools_dir=tmp_path / 'tools')
    if mode != 'ordinary':
        tools = [{'name': name, 'description': 'test', 'input_schema': {'type': 'object'},
                  'remote': {'scoped': True}} for name in (SHOT, CLICK)]
        monkeypatch.setattr(remote_runtime, 'list_remote_tools', AsyncMock(return_value=tools))
        asyncio.run(registry.load_remote_tools('http://test'))
    lookup = AsyncMock(return_value=scope)
    monkeypatch.setattr(remote_runtime, 'remote_scope', lookup)
    monkeypatch.setattr(ai_step, 'auto_discover_and_register', Mock())
    monkeypatch.setattr(ai_step, 'load_external_plugins', Mock())
    monkeypatch.setattr(ai_step, 'assemble_initial_messages', Mock(return_value=([{'role': 'system', 'content': 'test'}], False, [])))
    hooks = HookRegistry()
    monkeypatch.setattr(ai_step, 'hook_registry', hooks)
    sentinel = object()

    async def fire(point, ctx):
        if point == 'before_step':
            loop = ctx.extra['loop_state']
            assert loop.remote_scope == scope
            assert loop.remote_scope is not scope
            assert loop.allowed_real_tools & {SHOT, CLICK} == set(scope)
            visible = {t['function']['name'] for t in loop.openai_tools}
            if tool_mode == 'json':
                visible = {name for name in (SHOT, CLICK) if f'### {name}\n' in loop.messages[0]['content']}
            assert visible & {SHOT, CLICK} == set(scope)
            return SimpleNamespace(action=sentinel)
        return SimpleNamespace(action=None)

    hooks.afire = fire
    rctx = SimpleNamespace(workspace_root=tmp_path, session_id='test', task_context={}, is_system_task=mode == 'system',
                           execution_id='' if mode == 'ordinary' else 'active')
    result = asyncio.run(ai_step.run_ai_node(rctx=rctx, provider=SimpleNamespace(name='test'),
                                              registry=registry, node=node, instruction='test', history=[]))
    assert result is sentinel
    assert lookup.await_count == int(mode not in {'ordinary', 'system'})


@pytest.mark.parametrize('case', ['bootstrap.coder', 'bootstrap.executor'], indirect=True)
def test_two_devices_and_engine(case, monkeypatch):
    from PIL import Image
    from supervisor.policy import PolicyEngine

    c = case
    broker = c.service.broker
    started = asyncio.Event()
    png = io.BytesIO()
    Image.new('RGB', (4, 4), 'white').save(png, 'PNG')
    policy_file = c.root / 'data/policy.yaml'
    policy_file.write_text(yaml.safe_dump({'tools': {'rules': [{'name': SHOT, 'decision': 'auto'}]}}))
    c.state.policy = PolicyEngine(workspace_root=c.root)

    async def simulate(name, args, config):
        if name == 'wait':
            started.set()
            await asyncio.sleep(30)
        data = {'ok': True, 'data': {'result': name}}
        if name == 'screenshot':
            data['attachments'] = [{'base64': base64.b64encode(png.getvalue()).decode(),
                                    'name': 'screen.png', 'mime_type': 'image/png'}]
        return data

    monkeypatch.setattr(device, 'execute', simulate)

    async def run():
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            url = f'http://127.0.0.1:{sock.getsockname()[1]}'
            srv = uvicorn.Server(uvicorn.Config(c.app, log_level='error', access_log=False))
            serving = asyncio.create_task(srv.serve(sockets=[sock]))
            devices = []
            try:
                await eventually(lambda: srv.started)
                for wid in ['a', 'b']:
                    consent = SimpleNamespace(request=AsyncMock(return_value=True), clear=Mock())
                    worker = device.create_worker(url, 'test', wid, wid, consent, [])
                    devices.append(asyncio.create_task(worker.run(url)))
                await eventually(lambda: len(broker.workers_by_id) == 2)
                async with httpx.AsyncClient(base_url=url, trust_env=False) as http:
                    assert (await http.get(API + 'status')).status_code == 401
                    http.headers['Authorization'] = 'Bearer cu-test-admin'
                    state = (await http.get(API + 'status')).json()
                    assert not state['grant'] and not state['desktop'] and len(state['devices']) == 2
                    assert (await http.post(API + 'start')).status_code == 409
                    registry = ToolRegistry(workspace_root=c.root, tools_dir=c.root / 'tools')
                    assert await registry.load_remote_tools(url, http) == 12
                    node = load_node(c.root, c.task.node_id)
                    assert SHOT not in build_node_tool_specs(node=node, registry=registry)[0]
                    ctx = context(c.task, http)
                    assert not await remote_scope(ctx)
                    grant = dict(session_id=c.sid, worker_id='b', mode='observe')
                    # A real negative control_ack must not grant any tools or block a retry.
                    consent.request.return_value = False
                    for reason, hint in [('hotkey_busy', 'Ctrl+Alt+F11 已被占用'), ('timeout', '确认已超时'),
                                         ('declined', '已拒绝'), ('window_unavailable', '无法显示授权窗口'),
                                         ('untrusted_reason', '请查看设备端日志')]:
                        consent.last_error = reason
                        denied = await http.post(API + 'grant', json=grant)
                        assert denied.status_code == 409 and hint in denied.json()['detail'], denied.text
                        assert reason not in denied.text
                        assert c.service.pending is None and c.service.grant is None
                        assert not await remote_scope(ctx)
                    consent.request.return_value = True
                    reply = await http.post(API + 'grant', json=grant)
                    assert reply.status_code == 200, reply.text
                    assert (await http.post(API + 'grant', json=grant)).status_code == 409
                    ctx.remote_scope = await remote_scope(ctx)
                    assert set(ctx.remote_scope) == {SHOT, 'remote_computer_wait'}
                    visible = build_node_tool_specs(node=node, registry=registry, remote_scope=ctx.remote_scope)[0]
                    assert SHOT in visible and CLICK not in visible
                    for change in [dict(worker_id='other'), dict(execution_id='stale'), dict(session_generation=0),
                                   dict(parent_session_id='other')]:
                        assert not await remote_scope(SimpleNamespace(**{**vars(ctx), **change}))
                    shot = await call_remote_tool(ctx, SHOT, {}, 5, url)
                    assert shot['ok'] and shot['worker_id'] == 'b', shot
                    assert (c.root / shot['attachments'][0]['path']).read_bytes() == png.getvalue()
                    await asyncio.wait_for(_check_model_screenshot(c, http, registry, node, monkeypatch), 10)
                    ctx.remote_scope[CLICK] = ctx.remote_scope[SHOT]
                    assert not (await call_remote_tool(ctx, CLICK, {}, 5, url))['ok']
                    waiting = asyncio.create_task(call_remote_tool(ctx, 'remote_computer_wait', {}, 10, url))
                    await asyncio.wait_for(started.wait(), 3)
                    assert (await http.post(API + 'revoke')).status_code == 200
                    assert not (await asyncio.wait_for(waiting, 2))['ok']
                    assert not await remote_scope(ctx)
                    grant.update(mode='control', worker_id='a')
                    assert (await http.post(API + 'grant', json=grant)).status_code == 200
                    assert not (await call_remote_tool(ctx, CLICK, {}, 5, url))['ok']
                    ctx.remote_scope = await remote_scope(ctx)
                    assert len(ctx.remote_scope) == 12
                    click = await call_remote_tool(ctx, CLICK, {'x': 2, 'y': 5}, 5, url)
                    assert click['ok'] and click['worker_id'] == 'a'
                    devices[0].cancel()
                    await eventually(lambda: c.service.grant is None)
                    assert not await remote_scope(ctx)
                    assert not (await call_remote_tool(ctx, SHOT, {}, 5, url))['ok']
            finally:
                for task in devices:
                    task.cancel()
                await asyncio.gather(*devices, return_exceptions=True)
                srv.should_exit = True
                await serving

    asyncio.run(run())


async def _check_model_screenshot(c, http, registry, node, monkeypatch):
    """The model's tool call must reach the granted WebSocket and return an image to Gemini."""
    from engine.builtin.attachment import AttachmentCollector
    from engine.builtin.plaintext import PlaintextRetryHandler
    from engine.context import RunContext
    from engine.hooks.registry import HookRegistry
    from engine.inference import ai_step, llm_call
    from providers import GeminiAIStudioProvider

    hooks = HookRegistry()
    hooks.register('after_tool_call', AttachmentCollector())
    hooks.register('before_response', PlaintextRetryHandler())
    monkeypatch.setattr(ai_step, 'hook_registry', hooks)
    monkeypatch.setattr(llm_call, 'hook_registry', hooks)
    monkeypatch.setattr(ai_step, 'auto_discover_and_register', Mock())
    monkeypatch.setattr(ai_step, 'load_external_plugins', Mock())
    node.tool_mode = 'json' if node.id == 'bootstrap.coder' else 'native'
    bodies = []

    def receive(request):
        bodies.append(json.loads(request.content))
        part = {'text': 'ok'}
        if len(bodies) == 1:
            if node.tool_mode == 'json':
                call = json.dumps({'name': SHOT, 'arguments': {}})
                part = {'text': f'<<<TOOL_CALL>>>\n{call}\n<<<END_TOOL_CALL>>>'}
            else:
                part = {'functionCall': {'name': SHOT, 'args': {}}}
        return httpx.Response(200, json={'candidates': [{'content': {'parts': [part]}, 'finishReason': 'STOP'}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as llm_http:
        provider = GeminiAIStudioProvider(http=llm_http, api_key='test', base_url='https://example.invalid',
                                          model='gemini-4-hydrogen')
        rctx = RunContext(workspace_root=c.root, llm_http=llm_http, **vars(context(c.task, http)))
        result = await ai_step.run_ai_node(rctx=rctx, provider=provider, registry=registry, node=node,
                                           instruction='check screenshot', history=[])
    assert result.action == 'finish' and len(bodies) == 2
    assert SHOT in json.dumps(bodies[0]) and CLICK not in json.dumps(bodies[0])
    parts = [p for content in bodies[1]['contents'] for p in content['parts']]
    assert any(part.get('inlineData', {}).get('data') for part in parts), str(parts)[-600:]
    assert any('/remote/b/' in a['path'] for a in rctx._restart_tool_attachments)


@pytest.mark.parametrize('case', ['bootstrap.coder'], indirect=True)
@pytest.mark.parametrize('tool_mode', ['json', 'native', 'fake-native'])
@pytest.mark.parametrize('mode', ['observe', 'control'])
def test_coder_consent_during_inference(case, monkeypatch, tool_mode, mode):
    """Trace a real branch, late device, user preempt and revocation to the Gemini wire body."""
    from engine.builtin.preempt import PreemptChecker
    from engine.context import RunContext
    from engine.hooks.registry import HookRegistry
    from engine.hooks.types import HookResult
    from engine.inference import ai_step, llm_call
    from engine.inference.pseudo_handlers import _extract_cache_warm_fork_prefix
    from engine.protocol import TaskAction
    from providers import GeminiAIStudioProvider

    c = case
    node = load_node(c.root, c.task.node_id)
    assert node.id == 'bootstrap.coder' and c.task.input['parent_session_id'] == c.sid
    node.tool_mode = tool_mode
    registry = ToolRegistry(workspace_root=c.root, tools_dir=c.root / 'tools')
    hooks = HookRegistry()
    hooks.register('before_step', PreemptChecker())
    monkeypatch.setattr(ai_step, 'hook_registry', hooks)
    monkeypatch.setattr(llm_call, 'hook_registry', hooks)
    monkeypatch.setattr(ai_step, 'auto_discover_and_register', Mock())
    monkeypatch.setattr(ai_step, 'load_external_plugins', Mock())
    bodies, scopes, prefixes = [], [], []
    broker = c.service.broker
    broker.control = AsyncMock(return_value=True)

    def receive(request):
        bodies.append(json.loads(request.content))
        reply = {'candidates': [{'content': {'parts': [{'text': 'ok'}]}, 'finishReason': 'STOP'}]}
        return httpx.Response(200, text='data: ' + json.dumps(reply) + '\n\n')

    async def next_step(ctx):
        loop = ctx.extra['loop_state']
        scopes.append(set(loop.allowed_real_tools) & set(loop.remote_scope))
        prefixes.append(_extract_cache_warm_fork_prefix(loop))
        if len(bodies) == 1:
            worker = device.create_worker('http://localhost', 'test', 'dev', 'desktop', Mock(), [])
            await broker.register_worker(websocket=None, token='test', hello=worker._hello())
            await c.service.authorize(c.sid, 'dev', mode)
            response = await ctx.rctx.http.post(f'/v1/tasks/{c.task.task_id}/preempt', json={
                'user_input': True, 'message': 'check-cu-now', 'request_id': 'second',
            })
            response.raise_for_status()
        elif len(bodies) == 2:
            await c.service.revoke()
        elif len(bodies) == 3:
            await c.service.authorize(c.sid, 'dev', 'control')
        else:
            return HookResult(action=TaskAction(action='finish', node_id=node.id))
        return HookResult(modified=True)

    hooks.register('before_response', next_step)

    async def run():
        async with (httpx.AsyncClient(transport=httpx.ASGITransport(app=c.app), base_url='http://test',
                                     headers={'Authorization': 'Bearer cu-test-admin'}) as http,
                    httpx.AsyncClient(transport=httpx.MockTransport(receive)) as llm_http):
            provider = GeminiAIStudioProvider(http=llm_http, api_key='test', base_url='https://example.invalid',
                                              model='gemini-4-hydrogen')
            assert await registry.load_remote_tools('http://test', http) == 0
            for _ in range(2):
                rctx = RunContext(workspace_root=c.root, llm_http=llm_http, **vars(context(c.task, http)))
                result = await ai_step.run_ai_node(rctx=rctx, provider=provider, registry=registry, node=node,
                                                   instruction='work', history=[], streaming=True)
                assert result.action == 'finish'

    asyncio.run(run())
    full = {'remote_computer_' + name for name in device.TOOLS}
    expected = full if mode == 'control' else {SHOT, 'remote_computer_wait'}
    assert scopes == [set(), expected, set(), set(), full]
    assert 'check-cu-now' in json.dumps(bodies[1]['contents'])
    assert SHOT not in json.dumps(prefixes[1])
    for body, scope in zip(bodies, scopes, strict=True):
        prompt = body['systemInstruction']['parts'][0]['text']
        if tool_mode == 'json':
            assert 'tools' not in body and prompt.count('[TOOL_USE_INSTRUCTIONS]') == 1
            names = [line[4:] for line in prompt.splitlines() if line.startswith('### ')]
        else:
            names = [fn['name'] for fn in body['tools'][0]['functionDeclarations']]
        assert sorted(n for n in names if n.startswith('remote_computer_')) == sorted(scope)
        assert 'list_dir' in names


def test_managed_schema_and_disposal(case):
    async def run():
        broker = case.service.broker
        worker = device.create_worker('http://localhost', 'test', 'test', 'test', Mock(), [])
        hello = worker._hello()
        for invalid in [{**hello, 'capabilities': {}}, {**hello, 'tools': [{'name': 'extra', 'input_schema': {}}]}]:
            assert not (await broker.register_worker(websocket=None, token='test', hello=invalid))['accepted']
        assert not (await broker.register_worker(websocket=None, token='other', hello=hello))['accepted']
        hello['tools'][0]['description'] = 'untrusted'
        assert (await broker.register_worker(websocket=None, token='test', hello=hello))['accepted']
        assert not any('untrusted' in spec['description'] for spec in broker.list_tools())
        case.state.plugin_admin_unload('computer_use')
        assert broker.policies['computer'] is None
        assert not (await broker.register_worker(websocket=None, token='test', hello=hello))['accepted']
    asyncio.run(run())


def test_dispatch_scope_and_cancel(case):
    c = case

    async def run():
        svc = c.service
        broker = svc.broker
        worker = device.create_worker('http://localhost', 'test', 'device', 'device', Mock(), [])
        assert (await broker.register_worker(websocket=None, token='test', hello=worker._hello()))['accepted']
        broker.control = AsyncMock(return_value=True)
        await svc.authorize(c.sid, 'device', 'control')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=c.app), base_url='http://test',
                                     headers={'Authorization': 'Bearer cu-test-admin'}) as http:
            c.task.node_id = 'bootstrap.shell_orchestrator'
            assert not await remote_scope(context(c.task, http))
            origin = {'parent_session_id': c.sid, 'caller_node_id': c.task.node_id,
                      'origin_task_id': c.task.task_id, 'origin_execution_id': c.task.execution_id}
            reply = await http.post('/v1/inbound', json={
                'channel': 'web', 'conversation_key': 'agent:bootstrap.executor:web:test',
                'entry_node_id': 'bootstrap.executor', 'text': 'work',
                'dispatch_origin': origin, 'dispatch_context_mode': 'fresh',
            })
            assert reply.status_code == 200, reply.text
            child = c.state.tasks[c.state.assign_next_task(worker_id='engine')['task_id']]
            ctx = context(child, http)
            assert len(await remote_scope(ctx)) == 12
            child.input['_system_task'] = True
            assert not await remote_scope(ctx)
            child.input['_system_task'] = False
            child.input['_dispatch_origin']['origin_execution_id'] = 'stale'
            assert not await remote_scope(ctx)
            child.input['_dispatch_origin']['origin_execution_id'] = c.task.execution_id
            c.state.cancel_session(c.sid)
            assert svc.grant is None and not await remote_scope(ctx)
            await eventually(lambda: broker.control.await_count == 2)
    asyncio.run(run())


def test_local_lifecycle_and_preferences(case):
    svc = case.service
    svc.url = 'http://127.0.0.1:8765'
    proc = Mock(stdin=Mock(), returncode=0)
    proc.poll.return_value = None
    proc.stdin.__enter__ = Mock(return_value=proc.stdin)
    proc.stdin.__exit__ = Mock(return_value=False)
    with patch('subprocess.Popen', return_value=proc) as launch:
        svc.start()
        svc.start()
        launch.assert_called_once()
        assert svc.local_id in svc.broker.local_configs
        assert 'CLONOTH_ADMIN_TOKEN' not in launch.call_args.kwargs['env']
        assert 'desktop-' not in svc.broker.config_path.read_text()
        svc.save(svc.config.model_copy(update={'quality': 65}))
        assert yaml.safe_load(svc.path.read_text())['quality'] == 65
        svc.close()
        assert not svc.broker.local_configs
        proc.terminate.assert_called_once()
        proc.wait.assert_called_once()
