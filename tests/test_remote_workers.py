"""Ordinary workers: real Supervisor claims, enrollment, API policies and direct/relay SDK calls."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import uvicorn
import yaml

from remote_worker_sdk.clonoth_remote_worker import RemoteWorker
from supervisor import admin_api
from supervisor.api import create_app
from supervisor.config_store import ConfigStore
from supervisor.eventlog import EventLog
from supervisor.remote_workers import RemoteWorkerUnavailable
from supervisor.state import SupervisorState
from supervisor.worker_directory import WorkerDirectory

ADMIN = '/v1/admin/remote-workers'
DEVICES = '/v1/remote/devices'
AUTH = {'Authorization': 'Bearer worker-test-admin'}
TOOL = 'remote_example_echo'


@pytest.fixture
def app_case(tmp_path, monkeypatch):
    monkeypatch.setattr(admin_api, '_admin_token', 'worker-test-admin')
    monkeypatch.setattr(admin_api, '_web_auth', None)
    shutil.copytree(Path(__file__).resolve().parents[1] / 'config/nodes', tmp_path / 'config/nodes')
    state = SupervisorState(workspace_root=tmp_path, eventlog=EventLog(tmp_path / 'data/events.jsonl', run_id='worker'),
                            policy=SimpleNamespace())
    state._default_entry_node = lambda: 'bootstrap.coder'
    app = create_app(state=state, process_manager=None, config_store=ConfigStore(path=tmp_path / 'data/config.yaml'))
    sid = state.get_or_create_session(channel='web', conversation_key='web:worker')
    tid = state.execution_runtime.submit_input(sid, 'work', 'first')['task_id']
    assert state.assign_next_task(worker_id='engine')['task_id'] == tid
    task = state.tasks[tid]
    ctx = dict(session_id=sid, task_id=tid, execution_id=task.execution_id, worker_id=task.worker_id,
               session_generation=task.session_generation)
    return SimpleNamespace(root=tmp_path, app=app, broker=state.remote_workers, ctx=ctx,
                           override=f'/v1/sessions/{sid}/remote_worker_override')


def client(case, host='127.0.0.1'):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=case.app, client=(host, 1234)),
                             base_url='http://127.0.0.1', headers=AUTH)


async def enable(http, mode='session'):
    response = await http.post(ADMIN, json={'action': 'rotate'})
    assert response.headers['cache-control'] == 'no-store'
    token = response.json()['token']
    assert token.startswith('cln_join_')
    response = await http.post(ADMIN, json={'action': 'settings', 'enabled': True, 'default_mode': mode})
    assert response.status_code == 200
    return token


def worker(wid, **kwargs):
    w = RemoteWorker(wid, 'example', **kwargs)

    @w.tool('echo', 'Echo text', {'type': 'object', 'properties': {'value': {'type': 'string'}}})
    def echo(args):
        return wid + ':' + args['value']

    return w


async def register(case, wid, token, **changes):
    hello = {**worker(wid)._hello(), **changes}
    return await case.broker.register_worker(websocket=AsyncMock(), token=token, hello=hello)


@pytest.mark.asyncio
async def test_partial_enrollment_settings_preserve_other_clients_changes(app_case):
    async with client(app_case) as desktop, client(app_case, '192.0.2.1') as phone:
        await enable(desktop)
        assert (await desktop.post(ADMIN, json={'action': 'settings', 'enabled': False})).is_success
        assert (await phone.post(ADMIN, json={'action': 'settings', 'default_mode': 'global'})).is_success
        settings = (await desktop.get(DEVICES)).json()
        assert not settings['enabled'] and settings['default_mode'] == 'global'
        assert (await desktop.post(ADMIN, json={'action': 'settings', 'enabled': True})).is_success
        assert (await phone.get(DEVICES)).json()['default_mode'] == 'global'
        for invalid in ({}, {'enabled': None}, {'default_mode': None, 'enabled': False}):
            assert (await phone.post(ADMIN, json={'action': 'settings', **invalid})).status_code == 400
        assert (await desktop.get(DEVICES)).json()['enabled']


@pytest.mark.asyncio
async def test_identity_lifecycle_and_review(app_case):
    c = app_case
    b = c.broker
    async with client(c) as http, client(c, '192.0.2.1') as remote:
        assert (await http.post(ADMIN, json={'action': 'rotate'}, headers={'Authorization': ''})).status_code == 401
        remote.headers.update({'X-Forwarded-For': '192.0.2.12', 'Host': 'clonoth.example'})
        assert (await remote.get(DEVICES, headers={'Authorization': ''})).status_code == 401
        assert (await remote.post(ADMIN, json={'action': 'rotate'}, headers={'Authorization': 'Bearer wrong'})).status_code == 401
        key = await enable(remote)
        assert not (await register(c, 'one', 'worker-test-admin'))['accepted']
        for ns in ('computer', 'device', 'computer_hidden', 'device_hidden'):
            assert not (await register(c, 'bad', key, namespace=ns))['accepted']
        assert not (await register(c, 'bad', key, tools=[{'name': 'bad'}]))['accepted']
        malformed = worker('bad')._hello()['tools']
        malformed[0]['input_schema']['required'] = 'not-a-list'
        assert not (await register(c, 'bad', key, tools=malformed))['accepted']
        first = await register(c, 'one', key)
        secret = first['device_token']
        assert secret.startswith('cln_dev_') and b.can_admit_worker(secret)
        assert not (await register(c, 'one', key))['accepted']
        assert not (await register(c, 'two', secret))['accepted']
        assert not (await register(c, 'one', secret, namespace='other'))['accepted']
        assert not b.scope_for(c.ctx)
        local = (await http.get(DEVICES)).json()
        old = local['workers'][0]
        assert old['mode'] == 'session' and old['online']
        public = (await remote.get(DEVICES)).json()
        assert public == local and public['enabled'] and public['has_key']
        assert public['workers'][0]['definitions']['echo'] and old['revision']
        for credential in (key, secret):
            headers = {'Authorization': f'Bearer {credential}'}
            assert (await remote.post(ADMIN, json={'action': 'rotate'}, headers=headers)).status_code == 401
            assert (await remote.get(DEVICES, headers=headers)).status_code == 401
        for text in (json.dumps(local), json.dumps(public), b.directory.path.read_text(),
                     json.dumps(b.eventlog.list_all_events(), default=str)):
            assert key not in text and secret not in text
        if os.name == 'posix':
            assert b.directory.path.stat().st_mode & 0o077 == 0
        assert WorkerDirectory(b.directory.path.parent).device_for(secret)['worker_id'] == 'one'
        new_key = await enable(http)
        assert not b.can_admit_worker(key) and b.can_admit_worker(new_key)
        assert (await http.post(ADMIN, json={'action': 'settings', 'enabled': False, 'default_mode': 'session'})).is_success
        assert not b.can_admit_worker(new_key) and b.can_admit_worker(secret)
        tools = worker('one')._hello()['tools']
        tools[0]['description'] = 'Changed meaning'
        ack = await register(c, 'one', secret, tools=tools)
        assert ack['accepted'] and 'device_token' not in ack
        edited = (await http.get(DEVICES)).json()['workers'][0]
        assert edited['disabled_tools'] == ['echo'] and edited['changes'] != old['changes']
        update = dict(action='update', worker_id='one', mode='global', max_concurrency=2, disabled_tools=[])
        assert (await http.post(ADMIN, json={**update, 'revision': old['revision']})).status_code == 409
        assert (await remote.post(ADMIN, json={**update, 'revision': edited['revision']})).is_success
        assert TOOL in b.scope_for(c.ctx)
        assert (await remote.post(ADMIN, json={'action': 'revoke', 'worker_id': 'one'})).is_success
        assert not b.scope_for(c.ctx) and not b.can_admit_worker(secret)
        assert not (await register(c, 'one', secret))['accepted']
        assert not WorkerDirectory(b.directory.path.parent).device_for(secret)
        assert not (await register(c, 'one', await enable(http)))['accepted']


@pytest.mark.asyncio
async def test_override_pins_and_never_falls_back(app_case):
    c = app_case
    b = c.broker
    async with client(c) as http:
        key = await enable(http, 'global')
        a = await register(c, 'a', key)
        assert (await register(c, 'b', key))['accepted']
        assert (await http.put(c.override, json={'mode': 'custom', 'workers': ['a', 'b']})).status_code == 409
        assert (await http.put(c.override, json={'mode': 'custom', 'workers': ['a']})).is_success
        epoch = b.scope_for(c.ctx)[TOOL]
        assert not b.scope_for({**c.ctx, 'execution_id': 'fake'})
        async def call():
            return await b.create_call(registered_name=TOOL, arguments={'value': 'hi'}, timeout_sec=5,
                                       context={**c.ctx, 'scope': epoch})
        active = await call()
        assert active.worker_id == 'a'
        assert (await http.put(c.override, json={'mode': 'disabled'})).is_success
        assert active.cancel_requested and not b.scope_for(c.ctx)
        with pytest.raises(RemoteWorkerUnavailable):
            await call()
        await b.unregister_worker(a['connection_id'])
        assert (await http.put(c.override, json={'mode': 'custom', 'workers': ['a']})).is_success
        assert not b.scope_for(c.ctx)
        assert (await register(c, 'a', a['device_token']))['accepted']
        with pytest.raises(RemoteWorkerUnavailable):
            await call()
        assert (await http.delete(c.override)).json() == {'mode': 'inherit', 'workers': []}
        assert b.scope_for(c.ctx)[TOOL] != epoch


@pytest.mark.asyncio
async def test_android_session_consent_and_revocation(app_case):
    c = app_case
    broker = c.broker
    tools = json.loads((Path(__file__).parents[1] / 'adapters/mobile/android/worker-tools.json').read_text())
    async with client(c) as http:
        key = await enable(http)
        socket = AsyncMock()
        hello = {**worker('android-test')._hello(), 'namespace': 'android', 'tools': tools,
                 'capabilities': {'platform': 'Android', 'session_consent': 1}}
        ack = await broker.register_worker(websocket=socket, token=key, hello=hello)
        assert ack['accepted'] and ack['device_token'].startswith('cln_dev_')
        assert broker.scope_for(c.ctx) == {}
        choice = {'mode': 'custom', 'workers': ['android-test']}
        async def request():
            assert (await http.put(c.override, json=choice)).is_success
            scope = broker.scope_for(c.ctx)
            assert set(scope) == {f"remote_android_{tool['name']}" for tool in tools}
            ctx = {**c.ctx, 'scope': scope['remote_android_read'], 'consent_epoch': 'forged'}
            call = await broker.create_call(registered_name='remote_android_read', context=ctx,
                                            arguments={'mode': 'info', 'path': 'demo.txt'}, timeout_sec=20)
            frame = json.loads(socket.send_text.await_args.args[0])
            assert frame['type'] == 'tool_call' and frame['call_id'] == call.call_id
            claim = frame['context']
            assert set(claim) == {'session_id', 'session_generation', 'consent_epoch'}
            assert claim['session_id'] == c.ctx['session_id']
            assert claim['session_generation'] == c.ctx['session_generation']
            assert len(claim['consent_epoch']) == 32
            assert (await http.delete(c.override)).is_success
            assert call.cancel_requested and not broker.scope_for(c.ctx)
            await broker.handle_worker_message(ack['connection_id'], {'type': 'tool_cancelled', 'call_id': call.call_id})
            return claim['consent_epoch']
        assert await request() != await request()


@pytest.mark.asyncio
async def test_legacy_yaml_preserved(app_case):
    b = app_case.broker
    config = yaml.safe_dump({'workers': {'old': {'token_sha256': hashlib.sha256(b'old').hexdigest(),
        'namespaces': ['example'], 'allowed_tools': {'example': ['echo']}, 'allow_dynamic_schema': True}}})
    b.config_path.write_text(config)
    assert (await register(app_case, 'legacy', 'old'))['accepted']
    assert b.config_path.read_text() == config and TOOL in b.scope_for(app_case.ctx)
    assert b.directory.records['legacy']['legacy']
    with pytest.raises(ValueError):
        await b.manage_device(action='revoke', worker_id='legacy')


async def eventually(check):
    async with asyncio.timeout(12):
        while not check():
            await asyncio.sleep(.03)


@pytest.mark.asyncio
@pytest.mark.parametrize('via_relay', [False, pytest.param(True, marks=pytest.mark.skipif(
    not os.environ.get('CLONOTH_TEST_RELAY'), reason='set CLONOTH_TEST_RELAY to a local workerd URL'))])
async def test_sdk_round_trip_and_reconnect(app_case, via_relay):
    c = app_case
    b = c.broker
    cache = c.root / 'device.json'
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        url = f'http://127.0.0.1:{sock.getsockname()[1]}'
        server = uvicorn.Server(uvicorn.Config(c.app, log_level='error', access_log=False))
        serving = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            await eventually(lambda: server.started)
            async with httpx.AsyncClient(base_url=url, headers=AUTH, trust_env=False) as http:
                key = await enable(http)
                target = url
                if via_relay:
                    relay = os.environ['CLONOTH_TEST_RELAY']
                    assert relay.startswith('ws://127.0.0.1:')
                    admin_api.get_web_auth().setup('operator', 'test-password')
                    response = await http.put('/v1/admin/instance-access', json={'enabled': True, 'relay': relay})
                    target = response.json()['address']
                    assert target.startswith('https://cln3-')
                    if os.environ.get('CLONOTH_TEST_ANDROID_RELAY') == '1':
                        root = Path(__file__).resolve().parents[1]
                        tools = json.loads((root / 'adapters/mobile/android/worker-tools.json').read_text())
                        hello = {**worker('mobile-relay')._hello(), 'namespace': 'android', 'tools': tools,
                                 'capabilities': {'session_consent': 1, 'platform': 'Android'}}
                        proc = await asyncio.create_subprocess_exec(
                            'node', str(root / 'adapters/web/frontend/test/androidRelay.cjs'), '--local-relay',
                            stdin=asyncio.subprocess.PIPE)
                        try:
                            payload = json.dumps({'site': url, 'target': target, 'token': key, 'hello': hello}).encode()
                            await asyncio.wait_for(proc.communicate(payload), timeout=35)
                            assert proc.returncode == 0
                            assert b.directory.records['mobile-relay']['transport'] == 'relay'
                        finally:
                            if proc.returncode is None:
                                proc.kill()
                                await proc.wait()
                for supplied in (key, ''):
                    device = worker('box', token=supplied, credential_path=cache)
                    running = asyncio.create_task(device.run(target))
                    try:
                        await eventually(lambda: 'box' in b.workers_by_id and cache.exists())
                        assert key not in cache.read_text()
                        assert b.directory.records['box']['transport'] == ('relay' if via_relay else 'direct')
                        assert (await http.put(c.override, json={'mode': 'custom', 'workers': ['box']})).is_success
                        epoch = (await http.post('/v1/remote/scope', json=c.ctx)).json()[TOOL]
                        text = 'x' * 70000
                        opened = await http.post('/v1/remote/calls', json={'registered_name': TOOL,
                            'arguments': {'value': text}, 'context': {**c.ctx, 'scope': epoch}})
                        result = await b.wait_call_result(opened.json()['call_id'], 6)
                        assert result['data']['result'] == 'box:' + text
                    finally:
                        running.cancel()
                        await asyncio.gather(running, return_exceptions=True)
                    await eventually(lambda: 'box' not in b.workers_by_id)
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, 6)
