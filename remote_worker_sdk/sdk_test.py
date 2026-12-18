"""Run from the checkout root: python -m unittest remote_worker_sdk.sdk_test"""
import asyncio
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import websockets

from remote_worker_sdk.clonoth_remote_worker import RemoteWorker
from remote_worker_sdk.clonoth_remote_worker._credentials import Credentials
from remote_worker_sdk.clonoth_remote_worker._transport import target

JOIN = 'cln_join_example'
DEVICE = 'cln_dev_example'


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    def test_addresses(self):
        self.assertEqual(target('HTTPS://Example.com:443/'), target('wss://example.com'))
        self.assertEqual(target('http://127.0.0.1:8765'), ('ws://127.0.0.1:8765', None))
        self.assertEqual(target('http://192.168.1.2:8765'), ('ws://192.168.1.2:8765', None))
        identity = 'a' * 52
        self.assertEqual(target(f'https://cln3-{identity}.relay.example.invalid'),
                         (f'wss://relay.example/v3/instance/{identity}', identity))
        for url in ['https://cln3-bad.test', 'https://cln1-bad.test.invalid', 'https://example.invalid',
                    'http://example.com', 'ws://8.8.8.8', 'https://host?token=secret', 'https://user@host',
                    f'https://cln3-{identity}.relay.example.invalid:99999']:
            with self.subTest(url=url), self.assertRaises(ValueError):
                target(url)

    def test_credential_scope_and_corruption(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'identity.json'
            store = Credentials('wss://example.com', 'first', 'code', path)
            self.assertEqual(store.load(JOIN), JOIN)
            store.save(DEVICE)
            self.assertNotIn(JOIN, path.read_text())
            if os.name == 'posix':
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(store.load(''), DEVICE)
            self.assertEqual(store.load(JOIN), DEVICE)
            for origin, wid, ns in [('wss://elsewhere', 'first', 'code'), ('wss://example.com', 'second', 'code'),
                                    ('wss://example.com', 'first', 'image')]:
                with self.assertRaises(ValueError):
                    Credentials(origin, wid, ns, path).load(JOIN)
            path.write_text('{}')
            with self.assertRaises(ValueError):
                store.load(JOIN)

    async def test_direct_join_reconnect_revocation_and_legacy(self):
        connections = asyncio.Queue()

        async def accept(ws):
            headers = ws.request.headers if hasattr(ws, 'request') else ws.request_headers
            hello = json.loads(await ws.recv())
            await connections.put((headers['Authorization'], hello, ws))
            await ws.wait_closed()

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'worker.json'
            async with websockets.serve(accept, '127.0.0.1', 0) as server, asyncio.timeout(10):
                url = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}'
                for supplied, expected in [(JOIN, JOIN), ('', DEVICE), (JOIN, DEVICE), ('legacy', 'legacy')]:
                    worker = RemoteWorker('pc', 'code', supplied, credential_path=path)
                    if supplied:
                        self.assertNotIn(supplied, repr(worker))
                    worker.tool('ping', 'Ping')(lambda _: 'pong')
                    task = asyncio.create_task(worker.run(url))
                    try:
                        header, hello, ws = await connections.get()
                        self.assertEqual(header, 'Bearer ' + expected)
                        self.assertEqual(hello['type'], 'hello')
                        self.assertNotIn('token', hello)
                        ack = {'type': 'hello_ack', 'accepted': True}
                        if expected == JOIN:
                            ack['device_token'] = DEVICE
                        elif expected == DEVICE and supplied == JOIN:
                            await ws.send(json.dumps({'type': 'hello_ack', 'accepted': False}))
                            retry, _, _ = await connections.get()
                            self.assertEqual(retry, 'Bearer ' + DEVICE)
                            continue
                        await ws.send(json.dumps(ack))
                        await ws.send(json.dumps({'type': 'tool_call', 'tool_name': 'ping', 'call_id': 'one'}))
                        self.assertEqual(json.loads(await ws.recv())['data']['result'], 'pong')
                        self.assertEqual(json.loads(path.read_bytes())['token'], DEVICE)
                    finally:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)

    async def test_relay_handshake_and_bidirectional_fragments(self):
        # Exercise both sides of the actual instance protocol without a public DO.
        from supervisor.instance_host import _Admissions, _identity
        from remote_worker_sdk.clonoth_remote_worker import _relay

        secret = os.urandom(32)
        identity = _identity(secret)
        base = 'wss://relay.example/v3/instance/' + identity
        broker = SimpleNamespace(can_admit_worker=lambda token: token == JOIN, unregister_worker=AsyncMock(),
                                 register_worker=AsyncMock(return_value={'type': 'hello_ack', 'accepted': True,
                                                                       'connection_id': 'id', 'device_token': DEVICE}),
                                 handle_worker_message=AsyncMock())
        out = asyncio.Queue()
        auth = _Admissions(SimpleNamespace(state=SimpleNamespace(remote_workers=broker)),
                           SimpleNamespace(send=out.put), secret)
        self.addAsyncCleanup(auth.close)
        tag = b'\x80\0\0\1'

        async def post(url, packet):
            self.assertEqual(url, 'https://relay.example/v3/instance/' + identity + '/auth')
            self.assertNotIn(JOIN.encode(), packet)
            reply = await auth._exchange(tag, packet)
            return reply[33:] if reply[0] == 1 else reply[1:]

        with patch.object(_relay, '_post', post):
            with self.assertRaises(ValueError):
                await _relay.authenticate(base, 'different', JOIN)
            with self.assertRaises(PermissionError):
                await _relay.authenticate(base, identity, 'invalid')
            ticket, channel = await _relay.authenticate(base, identity, JOIN)
        self.assertEqual(len(ticket), 64)
        client = auth.grants[b'\0\0\0\1']

        async def receive():
            return (await asyncio.wait_for(out.get(), 2))[4:]

        socket = _relay.RelaySocket(SimpleNamespace(send=client.receive, recv=receive, close=AsyncMock()), channel)
        await socket.send(json.dumps({'type': 'hello'}))
        self.assertEqual(json.loads(await socket.recv())['device_token'], DEVICE)
        long = {'type': 'tool_result', 'value': '字' * 50000}
        await socket.send(json.dumps(long, ensure_ascii=False))
        broker.handle_worker_message.assert_awaited_once_with('id', long)
        await client.send(long)
        self.assertEqual(json.loads(await socket.recv()), long)


if __name__ == '__main__':
    unittest.main()
