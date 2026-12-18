"""Opt-in, outbound access to this Clonoth instance through the application relay."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import secrets
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request

from .admin_api import get_web_auth

log = logging.getLogger(__name__)
_MAX_MESSAGE = 32 * 1024 * 1024
_CHUNK = 59_999
_AUTH_LIMIT = 16_384
_AUTH_BIT = 1 << 31
_PROTOCOL = b'clonoth/instance/v3'
_KEM_PUBLIC = 1184
_NOISE_PACKET = 48
_WORKER_HELLO_TIMEOUT = 10
_LOOPBACK = {'localhost', '127.0.0.1'}


def _relay(value: str) -> str:
    """Keep the relay authority and the public identity in one URL-safe origin."""
    value = value.strip().lower()
    if not re.fullmatch(r'wss?://[a-z0-9.-]+(?::[0-9]{1,5})?/?', value):
        raise ValueError
    url = urlsplit(value)
    host = url.hostname or ''
    if len(host) > 180 or not all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', part)
                                  for part in host.split('.')):
        raise ValueError
    if host in _LOOPBACK:
        if url.scheme != 'ws' or url.port in (None, 443):
            raise ValueError
        host = '127.0.0.1'
    elif (url.scheme != 'wss' or '.' not in host or host.endswith(('.invalid', '.localhost'))
          or re.fullmatch(r'(?:\d+|0x[\da-f]+)', host.rsplit('.', 1)[-1])):
        raise ValueError
    if url.port == 0:
        raise ValueError
    port = f':{url.port}' if url.port and url.port != 443 else ''
    return f'{url.scheme}://{host}{port}'


def _signer(secret: bytes):
    from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey
    return MLDSA65PrivateKey.from_seed_bytes(secret)


def _identity(secret: bytes) -> str:
    public = _signer(secret).public_key().public_bytes_raw()
    return base64.b32encode(hashlib.sha256(public).digest()).decode('ascii').rstrip('=').lower()


class _WorkerChannel:
    """A broker socket for one relay tag, with no browser API or JWT context."""

    def __init__(self, client, broker, token: str):
        self.client = client
        self.broker = broker
        self.token = token
        self.connection = ''
        self.closed = False
        # The DO does not signal upgrades. Bound the entire wait for a complete
        # hello from ticket issuance, including idle upgrades and partial frames.
        self.deadline = asyncio.create_task(self._expire())

    async def _expire(self) -> None:
        await asyncio.sleep(_WORKER_HELLO_TIMEOUT)
        await self.close()

    async def receive(self, msg: dict) -> None:
        if self.closed:
            raise ValueError('Worker disconnected')
        if not self.connection:
            if msg.get('type') != 'hello':
                raise ValueError('Worker hello required')
            self.deadline.cancel()
            token, self.token = self.token, ''
            # Registration checks the credential again, including revocation
            # between the admission request and the first socket message.
            ack = await self.broker.register_worker(websocket=self, token=token, hello=msg, transport='relay')
            if ack.get('accepted'):
                self.connection = ack['connection_id']
            await self.client.send(ack)
            if not self.connection:
                await self.close()
            return
        if msg.get('type') not in ('heartbeat', 'tool_result', 'tool_cancelled', 'control_ack'):
            raise ValueError('Invalid worker message')
        await self.broker.handle_worker_message(self.connection, msg)

    async def send_text(self, text: str) -> None:
        if self.closed:
            raise ConnectionError('Worker disconnected')
        await self.client.send_bytes(text.encode('utf-8'))

    async def close(self, code: int = 1000, reason: str = '') -> None:
        if self.closed:
            return
        self.closed = True
        self.token = ''
        self.client.pending.clear()
        if self.deadline is not asyncio.current_task():
            self.deadline.cancel()
        client = self.client
        # On a peer-initiated disconnect the host already removed this tag.
        # Otherwise tell the DO to close just this client, never the host socket.
        notify = client.owner.get(client.tag) is client
        if notify:
            del client.owner[client.tag]
        if self.connection:
            await self.broker.unregister_worker(self.connection, reason='relay_disconnected')
        if notify:
            with contextlib.suppress(Exception):
                await client.socket.send(client.tag)


class _Client:
    """Each peer has independent keys, counters and one immutable role."""

    def __init__(self, app, socket, tag: bytes, channel, owner, worker_token: str = ''):
        from .instance_api import InstanceAPI

        self.tag = tag
        self.socket = socket
        self.channel = channel
        self.owner = owner
        self.lock = asyncio.Lock()
        self.pending = bytearray()
        self.api = (_WorkerChannel(self, app.state.remote_workers, worker_token) if worker_token
                    else InstanceAPI(app, self.send))

    async def send(self, message: dict) -> None:
        await self.send_bytes(json.dumps(message, separators=(',', ':'), ensure_ascii=False).encode())

    async def send_bytes(self, data: bytes) -> None:
        # Preserve Noise counter order and never interleave fragments of two replies.
        async with self.lock:
            if len(data) > _MAX_MESSAGE:
                await self.socket.send(self.tag)
                return
            for i in range(0, len(data), _CHUNK):
                last = int(i + _CHUNK >= len(data))
                frame = bytes([last]) + data[i:i + _CHUNK]
                await self.socket.send(self.tag + self.channel.encrypt(frame))

    async def receive(self, frame: bytes) -> None:
        data = self.channel.decrypt(frame)
        if len(data) < 2 or data[0] not in (0, 1) or len(self.pending) + len(data) - 1 > _MAX_MESSAGE:
            raise ValueError('Invalid fragment')
        self.pending.extend(data[1:])
        if data[0]:
            msg = json.loads(self.pending.decode('utf-8'))
            self.pending.clear()
            if not isinstance(msg, dict):
                raise ValueError('Invalid request')
            await self.api.receive(msg)


class _Admissions:
    """One host generation. HTTP tags have bit 31 set, socket tags have it clear."""

    def __init__(self, app, socket, secret: bytes):
        self.app, self.socket = app, socket
        self.signer = _signer(secret)
        self.public = self.signer.public_key().public_bytes_raw()
        self.challenges = {}
        self.grants: dict[bytes, _Client] = {}
        self.tasks: set[asyncio.Task] = set()

    async def dispatch(self, tag: bytes, frame: bytes) -> None:
        if len(self.tasks) >= 8:
            await self.socket.send(tag + b'\x03')
            return
        task = asyncio.create_task(self._respond(tag, frame))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _respond(self, tag: bytes, frame: bytes) -> None:
        try:
            async with asyncio.timeout(8):
                result = await self._exchange(tag, frame)
        except Exception:
            # Malformed ciphertext, unknown challenges and invalid envelopes must
            # not affect other clients or reveal any credential-dependent errors.
            result = b'\x02'
        try:
            await self.socket.send(tag + result)
        except Exception:
            log.debug('Instance authentication response disconnected')

    async def _exchange(self, tag: bytes, frame: bytes) -> bytes:
        from cryptography.hazmat.primitives.asymmetric.mlkem import MLKEM768PublicKey
        from noise.connection import NoiseConnection

        loop = asyncio.get_running_loop()
        if frame[:1] == b'\x01' and len(frame) == 1 + _KEM_PUBLIC:
            if len(self.challenges) >= 64:
                return b'\x03'
            # The host initiates Noise, using a fresh KEM secret as its PSK.
            # Sign both flights, including the client's one-time encapsulation key.
            psk, ciphertext = MLKEM768PublicKey.from_public_bytes(frame[1:]).encapsulate()
            challenge = secrets.token_bytes(16)
            header = challenge + self.public + ciphertext
            prologue = _PROTOCOL + frame + header
            channel = NoiseConnection.from_name(b'Noise_NNpsk0_25519_ChaChaPoly_BLAKE2s')
            channel.set_as_initiator()
            channel.set_psks(psk=psk)
            channel.set_prologue(prologue)
            channel.start_handshake()
            first = bytes(channel.write_message())
            signature = self.signer.sign(prologue + first)
            self.challenges[challenge] = channel
            loop.call_later(15, self.challenges.pop, challenge, None)
            return b'\x00' + header + first + signature

        if frame[:1] != b'\x02' or not 17 + _NOISE_PACKET + 17 <= len(frame) <= _AUTH_LIMIT:
            raise ValueError('Invalid authentication frame')
        # Remove before decrypting or yielding so a replay cannot run login twice.
        channel = self.challenges.pop(frame[1:17])
        end = 17 + _NOISE_PACKET
        if channel.read_message(frame[17:end]) or not channel.handshake_finished:
            raise ValueError('Invalid Noise handshake')
        msg = json.loads(channel.decrypt(frame[end:]).decode('utf-8'))
        if not isinstance(msg, dict):
            raise ValueError('Invalid request')
        client_tag = (int.from_bytes(tag, 'big') & ~_AUTH_BIT).to_bytes(4, 'big')
        if msg.get('type') == 'worker_auth':
            token = msg.get('token')
            if (set(msg) != {'type', 'token'} or not isinstance(token, str) or not token
                    or not self.app.state.remote_workers.can_admit_worker(token)):
                return b'\x00' + channel.encrypt(b'{"ok":false}')
            client = _Client(self.app, self.socket, client_tag, channel, self.grants, token)
            reply, admitted = {'ok': True}, True
        else:
            client = _Client(self.app, self.socket, client_tag, channel, self.grants)
            reply, admitted = await client.api.authenticate(msg)
        prefix = b'\x00'
        if admitted:
            if len(self.grants) >= 32:
                await client.api.close()
                return b'\x03'
            ticket = secrets.token_bytes(32)
            reply['ticket'] = ticket.hex()
            prefix = b'\x01' + ticket
            # The DO consumes the ticket at upgrade. The first encrypted socket
            # frame must continue this exact Noise session and its counters.
            self.grants[client_tag] = client
            if not isinstance(client.api, _WorkerChannel):
                loop.call_later(45, self.grants.pop, client_tag, None)
        return prefix + channel.encrypt(json.dumps(reply, separators=(',', ':')).encode())

    async def close(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.challenges.clear()
        while self.grants:
            _, client = self.grants.popitem()
            await client.api.close()


class InstanceHost:
    def __init__(self, app: FastAPI, data_dir: Path):
        self.app = app
        self.path = data_dir / 'keys.instance-access.json'
        self.lock = asyncio.Lock()
        self.task: asyncio.Task | None = None
        self.secret: bytes | None = None
        self.relay = ''
        self.address = ''
        self.state = 'off'
        self.clients: dict[bytes, _Client] = {}

    def status(self) -> dict:
        return {'enabled': self.task is not None, 'relay': self.relay, 'address': self.address,
                'state': self.state, 'clients': len(self.clients)}

    def _start(self, relay: str, secret: bytes) -> None:
        from noise.connection import NoiseConnection
        from websockets.asyncio.client import connect
        from .instance_api import InstanceAPI

        from cryptography.hazmat.primitives.asymmetric.mlkem import MLKEM768PrivateKey
        from cryptography.exceptions import UnsupportedAlgorithm
        try:
            identity = _identity(secret)
            # Some system OpenSSL providers expose the API without ML-KEM.
            MLKEM768PrivateKey.generate()
        except UnsupportedAlgorithm as exc:
            raise ImportError('ML-DSA-65/ML-KEM-768 unavailable') from exc
        url = urlsplit(relay)
        port = f':{url.port}' if url.port else ''
        self.address = f'https://cln3-{identity}.{url.hostname}.invalid{port}'
        self.state = 'connecting'
        self.task = asyncio.create_task(self._run(f'{relay}/v3/instance/{identity}/host', secret, connect))

    async def restore(self) -> None:
        if not self.path.exists():
            return
        try:
            config = json.loads(self.path.read_text(encoding='utf-8'))
            self.relay = _relay(config['relay'])
            # Never repurpose a legacy static X25519 private key as a signing seed.
            # Keep the old relay as a suggestion and require local opt-in again.
            if config.get('version') != 3:
                return
            seed = bytes.fromhex(config['key'])
            if len(seed) != 32:
                raise ValueError
            self.secret = seed
            if config['enabled'] is True:
                self._require_account()
                self._start(self.relay, self.secret)
        except Exception as error:
            self.state = 'error'
            log.warning('Cannot restore instance access (%s)', type(error).__name__)

    @staticmethod
    def _require_account() -> None:
        auth = get_web_auth()
        if not auth or not auth.available or not auth.setup_completed or not auth.jwt_secret:
            raise HTTPException(409, '请先在本机创建 Clonoth 登录账号。')

    async def stop(self) -> None:
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
            self.task = None
        self.state = 'off'
        self.address = ''

    async def configure(self, enabled: bool, relay: str) -> dict:
        async with self.lock:
            if enabled:
                self._require_account()
                try:
                    relay = _relay(relay)
                except ValueError:
                    raise HTTPException(400, '请填写有效的 wss:// 中继地址，不含路径、账号或参数。') from None
            else:
                relay = self.relay
            secret = self.secret if self.secret and len(self.secret) == 32 else os.urandom(32)
            await self.stop()
            try:
                if enabled:
                    self._start(relay, secret)
                if relay:
                    pending = self.path.with_suffix(f'.{secrets.token_hex(8)}.tmp')
                    pending.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        with os.fdopen(os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as output:
                            json.dump({'version': 3, 'enabled': enabled, 'relay': relay, 'key': secret.hex()}, output)
                        pending.replace(self.path)
                    finally:
                        pending.unlink(missing_ok=True)
                elif not enabled:
                    self.path.unlink(missing_ok=True)
                self.relay, self.secret = relay, secret
            except (ImportError, OSError) as error:
                await self.stop()
                self.state = 'error'
                if isinstance(error, ImportError):
                    raise HTTPException(503, '缺少远程连接依赖，请更新 Clonoth。') from None
                raise HTTPException(500, '保存失败。当前连接已停止，重启后可能恢复原设置。') from None
            return self.status()

    async def _run(self, target, secret, connect) -> None:
        delay = 1
        while True:
            try:
                async with connect(target, compression=None, max_size=60020, open_timeout=12,
                                   close_timeout=2, ping_interval=25, ping_timeout=30) as socket:
                    self.state = 'online'
                    delay = 1
                    await self._serve(socket, secret)
            except Exception as error:
                # Do not log the relay URL, frames or authentication material.
                log.info('Instance access disconnected (%s)', type(error).__name__)
            self.state = 'reconnecting'
            await asyncio.sleep(delay)
            delay = min(30, delay * 2)

    async def _serve(self, socket, secret: bytes) -> None:
        auth = _Admissions(self.app, socket, secret)
        try:
            async for packet in socket:
                if not isinstance(packet, bytes) or len(packet) < 4:
                    raise ValueError('Invalid relay frame')
                tag, frame = packet[:4], packet[4:]
                if tag[0] & 0x80:
                    await auth.dispatch(tag, frame)
                    continue
                client = self.clients.get(tag)
                if not frame:
                    client = self.clients.pop(tag, None) or auth.grants.pop(tag, None)
                    if client:
                        await client.api.close()
                    continue
                if client is None:
                    client = auth.grants.pop(tag, None)
                    if client is None or len(self.clients) >= 12:
                        if client:
                            await client.api.close()
                        await socket.send(tag)
                        continue
                    client.owner = self.clients
                    self.clients[tag] = client
                try:
                    await client.receive(frame)
                except Exception as error:
                    log.debug('Invalid instance client message (%s)', type(error).__name__)
                    self.clients.pop(tag, None)
                    await client.api.close()
                    await socket.send(tag)
        finally:
            await auth.close()
            clients = tuple(self.clients.values())
            self.clients.clear()
            await asyncio.gather(*(client.api.close() for client in clients), return_exceptions=True)


def require_local_settings(request: Request) -> None:
    # Also authenticated by the Supervisor middleware. Never permit the relay,
    # external browser origins or a reverse proxy to change local settings.
    if (not request.client or request.client.host not in {'127.0.0.1', '::1'}
            or request.url.hostname not in {'127.0.0.1', 'localhost', '::1'}
            or request.headers.get('origin', str(request.base_url).rstrip('/')) != str(request.base_url).rstrip('/')
            or any(h in request.headers for h in ('forwarded', 'x-forwarded-for', 'x-real-ip'))):
        raise HTTPException(403, '请从本机管理远程访问。')


def install_instance_access(app: FastAPI, data_dir: Path) -> None:
    host = InstanceHost(app, data_dir)
    app.router.add_event_handler('startup', host.restore)
    app.router.add_event_handler('shutdown', host.stop)

    @app.api_route('/v1/admin/instance-access', methods=['GET', 'PUT'])
    async def local_settings(request: Request):
        require_local_settings(request)
        if request.method == 'GET':
            return host.status()
        body = await request.json()
        if not isinstance(body, dict) or not isinstance(body.get('enabled'), bool) or not isinstance(body.get('relay', ''), str):
            raise HTTPException(400, '无效的远程访问设置。')
        return await host.configure(body['enabled'], body.get('relay', ''))
