"""Exercise relay dispatch against the Supervisor's real routes, auth and event log."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import Request
from fastapi.responses import RedirectResponse, StreamingResponse

from supervisor import admin_api, instance_api
from supervisor.api import create_app
from supervisor.config_store import ConfigStore
from supervisor.eventlog import EventLog
from supervisor.instance_api import InstanceAPI
from supervisor.instance_host import InstanceHost, _Admissions, _identity
from supervisor.policy import PolicyEngine
from supervisor.state import SupervisorState


class InstanceAPITests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.enterContext(patch.object(admin_api, '_admin_token', 'machine-only'))
        self.enterContext(patch.object(admin_api, '_web_auth', None))
        self.log = EventLog(root / 'data/events.jsonl', 'instance-api')
        state = SupervisorState(workspace_root=root, eventlog=self.log, policy=PolicyEngine(workspace_root=root))
        self.app = create_app(state=state, process_manager=None, config_store=ConfigStore(path=root / 'data/config.yaml'))
        self.auth = admin_api.get_web_auth()
        self.token = self.auth.setup('operator', 'test-password')['token']
        self.sent = asyncio.Queue()
        self.api = InstanceAPI(self.app, self.sent.put)
        self.addAsyncCleanup(self.api.close)

    async def receive(self):
        return await asyncio.wait_for(self.sent.get(), 4)

    def request(self, path, method='GET', rid=1, body=b'', **headers):
        return {'type': 'request', 'id': rid, 'path': path, 'method': method, 'headers': headers,
                'body': base64.b64encode(body).decode()}

    async def call(self, path, method='GET', **kwargs):
        msg = self.request(path, method, **kwargs)
        await self.api.receive(msg)
        reply = await self.receive()
        self.assertEqual((reply['type'], reply['id']), ('response', msg['id']))
        return reply

    async def test_login_and_scope(self):
        for path in ('/v1/health', '/v1/admin/auth/status'):
            self.assertEqual((await self.call(path))['status'], 200)
        login = await self.call('/v1/admin/auth/login', 'POST',
                                body=b'{"username":"operator","password":"test-password"}',
                                **{'Content-Type': 'application/json'})
        self.assertEqual(login['status'], 200)
        token = json.loads(base64.b64decode(login['body']))['token']
        self.assertIsNotNone(self.auth.verify_jwt(token))
        for auth in ('', 'Bearer machine-only', 'Bearer wrong'):
            self.assertEqual((await self.call('/v1/sessions', Authorization=auth))['status'], 401)
        self.assertEqual((await self.call('/v1/attachments/download', 'POST'))['status'], 401)
        self.assertEqual((await self.call('/v1/admin/auth/login'))['status'], 401)
        jwt = {'Authorization': f'Bearer {token}'}
        self.assertEqual((await self.call('/v1/sessions?channel=web', **jwt))['status'], 200)
        for path in ('/v1/admin/auth/setup', '/v1/admin/instance-access', '/v1/admin/instance-access/rotate',
                     '/v1/admin%2finstance-access?x=1', '/v1/admin/auth/%73etup'):
            self.assertEqual((await self.call(path, 'POST', **jwt))['status'], 403)
        for path in ('https://example.com/v1/health', '//example.com', '/web/', '/v1/../admin',
                     '/v1/%2e%2e/web', '/v1/%5Cfoo', '/v1/health#bad'):
            self.assertEqual((await self.call(path, **jwt))['status'], 400)
        self.assertEqual((await self.call('/v1/health', 'CONNECT', **jwt))['status'], 405)

    async def test_worker_management_with_authenticated_relay(self):
        path = '/v1/admin/remote-workers'
        headers = {'Content-Type': 'application/json'}
        for auth in ('', 'Bearer machine-only', 'Bearer invalid'):
            denied = await self.call(path, 'POST', body=b'{"action":"rotate"}', Authorization=auth, **headers)
            self.assertEqual(denied['status'], 401)
        headers['Authorization'] = f'Bearer {self.token}'
        reply = await self.call(path, 'POST', body=b'{"action":"rotate"}', **headers)
        self.assertEqual(reply['status'], 200)
        self.assertEqual(reply['headers']['cache-control'], 'no-store')
        key = json.loads(base64.b64decode(reply['body']))['token']
        self.assertTrue(key.startswith('cln_join_'))
        update = await self.call(path, 'POST', body=b'{"action":"settings","enabled":true,"default_mode":"session"}', **headers)
        self.assertEqual(update['status'], 200)
        inventory = await self.call('/v1/remote/devices', **headers)
        devices = json.loads(base64.b64decode(inventory['body']))
        self.assertTrue(devices['enabled'] and devices['has_key'])
        self.assertNotIn(key, str(devices))
        self.assertNotIn('join_hash', devices)

    async def test_short_auth_grants_only_for_valid_login_and_web_jwt(self):
        jwt = {'Authorization': f'Bearer {self.token}'}
        for path in ('/v1/health', '/v1/admin/auth/status'):
            reply, allowed = await self.api.authenticate(self.request(path))
            self.assertEqual(reply['status'], 200)
            self.assertFalse(allowed)
            if path == '/v1/health':
                self.assertEqual(json.loads(base64.b64decode(reply['body'])), {'status': 'ok'})
        for path in ('/v1/sessions', '/v1/admin/instance-access', '/v1/admin/auth/setup', '/v1/admin/remote-workers',
                     '/v1/admin/auth/check?arg=x', '/v1/admin/auth/%63heck'):
            reply, allowed = await self.api.authenticate(self.request(path, **jwt))
            self.assertEqual((reply['status'], allowed), (403, False))
        for token in ('', 'machine-only', 'bad-token', self.token):
            msg = self.request('/v1/admin/auth/check', Authorization=f'Bearer {token}')
            reply, allowed = await self.api.authenticate(msg)
            self.assertEqual((reply['status'], allowed), (200, True) if token == self.token else (401, False))
        for password in ('incorrect', 'test-password'):
            body = json.dumps({'username': 'operator', 'password': password}).encode()
            msg = self.request('/v1/admin/auth/login', 'POST', body=body, **{'Content-Type': 'application/json'})
            reply, allowed = await self.api.authenticate(msg)
            self.assertEqual((reply['status'], allowed), (200, True) if password == 'test-password' else (401, False))

    def admissions(self, secret):
        class Socket:
            send = self.sent.put

        auth = _Admissions(self.app, Socket(), secret)
        self.addAsyncCleanup(auth.close)
        return auth

    async def v3_request(self, auth, secret, check=None):
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric import mldsa, mlkem
        from noise.connection import NoiseConnection

        kem = mlkem.MLKEM768PrivateKey.generate()
        hello = b'\x01' + kem.public_key().public_bytes_raw()
        await auth.dispatch(b'\x80\0\0\1', hello)
        reply = await self.receive()
        self.assertEqual(reply[:5], b'\x80\0\0\1\0')
        self.assertFalse(auth.grants)
        body = reply[5:]
        self.assertEqual(len(body), 6413)
        challenge, public = body[:16], body[16:1968]
        ciphertext, first, signature = body[1968:3056], body[3056:3104], body[3104:]
        expected = mldsa.MLDSA65PrivateKey.from_seed_bytes(secret).public_key().public_bytes_raw()
        self.assertEqual(public, expected)
        fingerprint = base64.b32encode(hashlib.sha256(public).digest()).decode().rstrip('=').lower()
        self.assertEqual(_identity(secret), fingerprint)
        signer = mldsa.MLDSA65PublicKey.from_public_bytes(public)
        prologue = b'clonoth/instance/v3' + hello + challenge + public + ciphertext
        signer.verify(signature, prologue + first)
        # The signature must also bind the KEM ciphertext and first Noise message.
        with self.assertRaises(InvalidSignature):
            signer.verify(signature, prologue[:-1] + bytes([prologue[-1] ^ 1]) + first)
        with self.assertRaises(InvalidSignature):
            signer.verify(signature, prologue + first[:-1] + bytes([first[-1] ^ 1]))

        peer = NoiseConnection.from_name(b'Noise_NNpsk0_25519_ChaChaPoly_BLAKE2s')
        peer.set_as_responder()
        peer.set_prologue(prologue)
        peer.set_psks(psk=kem.decapsulate(ciphertext))
        peer.start_handshake()
        self.assertFalse(peer.read_message(first))
        second = peer.write_message()
        self.assertEqual(len(second), 48)
        if check is None:
            check = self.request('/v1/admin/auth/check', Authorization=f'Bearer {self.token}')
        return peer, b'\x02' + challenge + second + peer.encrypt(json.dumps(check).encode())

    async def test_v3_rejects_legacy_hello_and_tampered_auth_before_dispatch(self):
        secret = bytes(range(32))
        auth = self.admissions(secret)
        await auth.dispatch(b'\x80\0\0\4', b'\x01' + bytes(48))
        self.assertEqual(await self.receive(), b'\x80\0\0\4\2')
        self.assertFalse(auth.challenges)
        _, frame = await self.v3_request(auth, secret)
        corrupted = frame[:-1] + bytes([frame[-1] ^ 1])
        with patch.object(InstanceAPI, 'authenticate') as authenticate:
            # Even a failed attempt consumes the challenge.
            for packet in (corrupted, frame):
                await auth.dispatch(b'\x80\0\0\5', packet)
                self.assertEqual(await self.receive(), b'\x80\0\0\5\2')
            authenticate.assert_not_called()
        self.assertFalse(auth.grants)

    async def test_noise_challenge_is_single_use_and_socket_continues_same_channel(self):
        secret = bytes(range(32))
        auth = self.admissions(secret)
        peer, frame = await self.v3_request(auth, secret)
        await auth.dispatch(b'\x80\0\0\2', frame)
        await auth.dispatch(b'\x80\0\0\3', frame)
        replies = sorted([await self.receive(), await self.receive()])
        self.assertEqual(replies[1], b'\x80\0\0\3\2')
        grant = replies[0]
        self.assertEqual(grant[:5], b'\x80\0\0\2\1')
        payload = json.loads(peer.decrypt(grant[37:]))
        self.assertEqual(payload['ticket'], grant[5:37].hex())
        self.assertEqual(payload['status'], 200)
        self.assertNotIn(self.token.encode(), grant)
        self.assertEqual(list(auth.grants), [b'\0\0\0\2'])
        client = auth.grants[b'\0\0\0\2']
        self.addAsyncCleanup(client.api.close)
        request = self.request('/v1/sessions?channel=web', Authorization=f'Bearer {self.token}')
        await client.receive(peer.encrypt(b'\x01' + json.dumps(request).encode()))
        reply = await self.receive()
        self.assertEqual(reply[:4], client.tag)
        self.assertEqual(json.loads(peer.decrypt(reply[4:])[1:])['status'], 200)

    async def worker_ticket(self, auth, secret):
        peer, data = await self.v3_request(auth, secret, {'type': 'worker_auth', 'token': 'worker-secret'})
        await auth.dispatch(b'\x80\0\0\2', data)
        grant = await self.receive()
        self.assertEqual(grant[:5], b'\x80\0\0\2\1')
        self.assertNotIn(b'worker-secret', grant)
        self.assertEqual(json.loads(peer.decrypt(grant[37:])), {'ok': True, 'ticket': grant[5:37].hex()})
        return peer, auth.grants[b'\0\0\0\2']

    async def test_worker_admission_is_not_a_browser_login(self):
        secret = bytes(range(32))
        auth = self.admissions(secret)
        broker = self.app.state.remote_workers
        with patch.object(InstanceAPI, 'authenticate') as browser:
            for token in ('machine-only', self.token, '', None, 'invalid'):
                peer, data = await self.v3_request(auth, secret, {'type': 'worker_auth', 'token': token})
                await auth.dispatch(b'\x80\0\0\2', data)
                rejected = await self.receive()
                self.assertEqual(rejected[:5], b'\x80\0\0\2\0')
                self.assertEqual(json.loads(peer.decrypt(rejected[5:])), {'ok': False})
                self.assertFalse(auth.grants)
            with patch.object(broker, 'can_admit_worker', return_value=True):
                peer, client = await self.worker_ticket(auth, secret)
            with self.assertRaises(ValueError):
                request = self.request('/v1/sessions', Authorization=f'Bearer {self.token}')
                await client.receive(peer.encrypt(b'\x01' + json.dumps(request).encode()))
            browser.assert_not_called()
        self.assertTrue(self.sent.empty())
        await auth.close()
        self.assertFalse(auth.grants)
        self.assertTrue(client.api.closed)
        self.assertFalse(client.api.token)

    async def test_worker_relay_registration_frames_and_disconnect(self):
        secret = bytes(range(32))
        auth = self.admissions(secret)
        broker = self.app.state.remote_workers
        with patch.object(broker, 'can_admit_worker', return_value=True) as admit:
            peer, client = await self.worker_ticket(auth, secret)
            admit.assert_called_once_with('worker-secret')
        hello = {'type': 'hello', 'worker_id': 'preview', 'tools': [{'name': 'read'}]}
        ack = {'type': 'hello_ack', 'accepted': True, 'connection_id': 'connection'}
        heartbeat = {'type': 'heartbeat', 'running_calls': 0}
        raw = json.dumps(hello).encode()
        host = InstanceHost(self.app, Path('.'))

        async def socket():
            yield client.tag + peer.encrypt(b'\0' + raw[:5])
            self.assertFalse(auth.grants)
            self.assertEqual(host.clients[client.tag], client)
            register.assert_not_awaited()
            yield client.tag + peer.encrypt(b'\1' + raw[5:])
            register.assert_awaited_once_with(websocket=client.api, token='worker-secret', hello=hello, transport='relay')
            self.assertFalse(client.api.token)
            packet = await self.receive()
            self.assertEqual(packet[:4], client.tag)
            self.assertEqual(json.loads(peer.decrypt(packet[4:])[1:]), ack)
            yield client.tag + peer.encrypt(b'\1' + json.dumps(heartbeat).encode())
            handle.assert_awaited_once_with('connection', heartbeat)
            call = json.dumps({'type': 'tool_call', 'arguments': {'text': 'a' * 60000}})
            await client.api.send_text(call)
            first, last = [peer.decrypt((await self.receive())[4:]) for _ in range(2)]
            self.assertEqual((first[0], last[0]), (0, 1))
            self.assertEqual((first[1:] + last[1:]).decode(), call)
            # A worker cannot switch to the browser session channel, even with a JWT.
            msg = {'type': 'ws', 'data': json.dumps({'type': 'auth', 'token': self.token})}
            yield client.tag + peer.encrypt(b'\1' + json.dumps(msg).encode())

        class Socket:
            send = self.sent.put

            def __aiter__(self):
                return socket()

        with (patch('supervisor.instance_host._Admissions', return_value=auth),
              patch.object(broker, 'register_worker', new=AsyncMock(return_value=ack)) as register,
              patch.object(broker, 'handle_worker_message', new=AsyncMock()) as handle,
              patch.object(broker, 'unregister_worker', new=AsyncMock()) as unregister):
            await host._serve(Socket(), secret)
            self.assertEqual(await self.receive(), client.tag)
            unregister.assert_awaited_once_with('connection', reason='relay_disconnected')
            handle.assert_awaited_once()
            self.assertFalse(host.clients)
            self.assertTrue(client.api.closed)
            self.assertFalse(self.log._global_subscribers)

    async def test_worker_ticket_alone_cannot_register_after_revocation(self):
        secret = bytes(range(32))
        auth = self.admissions(secret)
        broker = self.app.state.remote_workers
        with patch.object(broker, 'can_admit_worker', return_value=True):
            peer, client = await self.worker_ticket(auth, secret)
        # Only admission was allowed. The real broker no longer accepts that token.
        hello = {'type': 'hello', 'protocol_version': 1, 'worker_id': 'preview', 'namespace': 'demo',
                 'tools': [{'name': 'read', 'description': 'Read', 'input_schema': {'type': 'object'}}]}
        await client.receive(peer.encrypt(b'\1' + json.dumps(hello).encode()))
        reply = await self.receive()
        self.assertFalse(json.loads(peer.decrypt(reply[4:])[1:])['accepted'])
        self.assertEqual(await self.receive(), client.tag)
        self.assertTrue(client.api.closed)
        self.assertFalse(auth.grants)
        self.assertNotIn('preview', broker.workers_by_id)

    async def test_worker_ticket_times_out_without_complete_hello(self):
        secret = bytes(range(32))
        auth = self.admissions(secret)
        broker = self.app.state.remote_workers
        with (patch.object(broker, 'can_admit_worker', return_value=True),
              patch('supervisor.instance_host._WORKER_HELLO_TIMEOUT', 0.1),
              patch.object(broker, 'register_worker', new=AsyncMock()) as register):
            peer, client = await self.worker_ticket(auth, secret)
            await client.receive(peer.encrypt(b'\0{"type":'))
            self.assertEqual(await self.receive(), client.tag)
            self.assertFalse(auth.grants)
            self.assertFalse(client.api.token)
            register.assert_not_awaited()

    async def test_headers_and_app_permissions(self):
        @self.app.get('/v1/inspect')
        async def inspect(request: Request):
            return {'kind': request.state.auth_kind, 'query': request.query_params.get('query'),
                    'headers': dict(request.headers)}

        @self.app.get('/v1/machine')
        async def machine(request: Request):
            admin_api.verify_admin_token(request, allow_jwt=False)
            return {'ok': True}

        @self.app.get('/v1/redirect')
        async def redirect():
            return RedirectResponse('https://example.com/')

        jwt = {'authorization': f'Bearer {self.token}'}
        reply = await self.call('/v1/inspect?query=a%2Fb', **jwt, **{'X-Forwarded-For': '127.0.0.1',
                                'Cookie': 'secret', 'Host': 'other.example', 'Origin': 'https://other.example'})
        data = json.loads(base64.b64decode(reply['body']))
        self.assertEqual(data['kind'], 'jwt')
        self.assertEqual(data['query'], 'a/b')
        self.assertEqual(data['headers']['host'], 'instance.invalid')
        self.assertFalse({'cookie', 'origin', 'x-forwarded-for'} & data['headers'].keys())
        self.assertEqual((await self.call('/v1/machine', **jwt))['status'], 401)
        reply = await self.call('/v1/redirect', **jwt)
        self.assertEqual(reply['status'], 307)
        self.assertNotIn('location', reply['headers'])

    async def test_boundaries_and_cancellation(self):
        started, cancelled = asyncio.Event(), asyncio.Event()

        @self.app.get('/v1/wait')
        async def wait():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        @self.app.get('/v1/large')
        async def large():
            return StreamingResponse(iter([b'x' * 800, b'y' * 800]))

        jwt = {'Authorization': f'Bearer {self.token}'}
        with patch.object(instance_api, '_MAX_MESSAGE', 2048):
            self.assertEqual((await self.call('/v1/large', **jwt))['status'], 413)
            self.assertEqual((await self.call('/v1/health', body=b'x' * 1500))['status'], 413)
        with patch.object(instance_api, '_MAX_REQUESTS', 2):
            await self.api.receive(self.request('/v1/wait', rid=3, **jwt))
            await asyncio.wait_for(started.wait(), 2)
            self.assertEqual((await self.call('/v1/health'))['status'], 200)
            await self.api.receive(self.request('/v1/wait', rid=4, **jwt))
            self.assertEqual((await self.call('/v1/health', rid=5))['status'], 429)
            await self.api.receive({'type': 'cancel', 'id': 3})
            await asyncio.wait_for(cancelled.wait(), 2)
            await self.api.close()
            self.assertTrue(self.sent.empty())
            self.assertFalse(self.api._requests)

    async def test_cancellation_after_a_reply_starts_keeps_framing_intact(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def send(reply):
            started.set()
            await release.wait()
            await self.sent.put(reply)

        self.api.send = send
        await self.api.receive(self.request('/v1/health'))
        await asyncio.wait_for(started.wait(), 2)
        await self.api.receive({'type': 'cancel', 'id': 1})
        release.set()
        self.assertEqual((await self.receive())['status'], 200)

    async def test_global_ws_requires_jwt_and_can_reopen(self):
        async def frame(**data):
            await self.api.receive({'type': 'ws', 'data': json.dumps(data)})

        for invalid in ('machine-only', 'wrong'):
            await frame(type='auth', token=invalid)
            self.assertEqual(await self.receive(), {'type': 'auth-expired'})
            self.assertFalse(self.log._global_subscribers)
        for _ in range(2):
            await frame(type='auth', token=self.token)
            await frame(last_seq=0, notification_sync=True)
            self.assertEqual(json.loads((await self.receive())['data']), {'type': 'notification_ready'})
            self.log.append(session_id='example', component='test', type_='test-event', payload={'text': 'ok'})
            packet = await self.receive()
            self.assertEqual(packet['type'], 'ws')
            self.assertEqual(json.loads(packet['data'])['payload'], {'text': 'ok'})
            await self.api.receive({'type': 'ws-close'})
            self.assertFalse(self.log._global_subscribers)
        await frame(type='auth', token=self.token)
        await frame(notification_sync=True)
        await self.receive()
        with patch.object(self.auth, 'verify_jwt', return_value=None):
            self.log.append(session_id='example', component='test', type_='expired')
            self.assertEqual(await self.receive(), {'type': 'auth-expired'})
        self.assertFalse(self.log._global_subscribers)
