"""Dispatch one encrypted instance client's requests inside the Supervisor app."""
from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Awaitable, Callable

import httpx

from .admin_api import get_web_auth

_MAX_MESSAGE = 32 * 1024 * 1024
_MAX_REQUESTS = 16
_PUBLIC = {('GET', '/v1/health'), ('GET', '/v1/admin/auth/status'), ('POST', '/v1/admin/auth/login')}
_LOCAL = ('/v1/admin/auth/setup', '/v1/admin/instance-access', '/v1/admin/remote-workers')
_REQUEST_HEADERS = {'authorization', 'content-type', 'accept', 'range'}
_RESPONSE_HEADERS = {'content-type', 'content-disposition', 'content-length', 'content-range', 'accept-ranges', 'cache-control'}
# Keep all relay logins in one rate-limit bucket, separate from local operators.
_CLIENT = ('192.0.2.1', 0)


def _valid_jwt(token: str) -> bool:
    auth = get_web_auth()
    return bool(token and auth and auth.available and auth.setup_completed and auth.verify_jwt(token) is not None)


def _size(value: dict) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode())


def _response(rid: int, status: int, headers: dict | None = None) -> dict:
    return {'type': 'response', 'id': rid, 'status': status, 'headers': headers or {}, 'body': ''}


class InstanceAPI:
    def __init__(self, app, send: Callable[[dict], Awaitable[None]]):
        self.app = app
        self.send = send
        self._requests: dict[int, asyncio.Task] = {}
        self._replying: set[int] = set()
        self._ws: asyncio.Task | None = None
        self._incoming: asyncio.Queue | None = None
        self._closed = False

    async def receive(self, msg: dict) -> None:
        if self._closed:
            return
        kind = msg.get('type')
        if kind == 'ws-close':
            await self._disconnect()
            return
        if kind == 'ws':
            await self._frame(msg.get('data'))
            return
        rid = msg.get('id')
        if type(rid) is not int or not 0 < rid <= 2**53 - 1:
            raise ValueError('Invalid request ID')
        if kind == 'cancel':
            # Once encryption has started, stopping between two fragments would
            # corrupt the rest of the channel. The client ignores late replies.
            if rid not in self._replying and (task := self._requests.get(rid)):
                task.cancel()
            return
        # A consumer can submit another request before done callbacks get a turn.
        self._requests = {key: task for key, task in self._requests.items() if not task.done()}
        if kind != 'request' or rid in self._requests:
            raise ValueError('Invalid or duplicate request')
        if len(self._requests) >= _MAX_REQUESTS:
            await self.send(_response(rid, 429))
            return
        self._requests[rid] = asyncio.create_task(self._dispatch(msg))

    async def _dispatch(self, msg: dict) -> None:
        rid = msg['id']
        try:
            async with asyncio.timeout(90):
                reply = await self._request(msg)
        except TimeoutError:
            reply = _response(rid, 504)
        except (ValueError, TypeError, httpx.InvalidURL):
            reply = _response(rid, 400)
        except Exception:
            reply = _response(rid, 500)
        if not self._closed:
            self._replying.add(rid)
            try:
                await self.send(reply)
            finally:
                self._replying.discard(rid)

    async def authenticate(self, msg: dict) -> tuple[dict, bool]:
        """Only short, explicitly allowed requests may run before socket admission."""
        route = (msg.get('method'), msg.get('path'))
        check = ('GET', '/v1/admin/auth/check')
        login = ('POST', '/v1/admin/auth/login')
        if route not in _PUBLIC and route != check:
            return _response(1, 403), False
        reply = await self._request({**msg, 'id': 1})
        if reply['status'] != 200:
            return reply, False
        if route == ('GET', '/v1/health'):
            # The server picker only needs liveness, not run IDs or uptime.
            reply['body'] = base64.b64encode(b'{"status":"ok"}').decode('ascii')
            reply['headers'] = {'content-type': 'application/json'}
        if route in (login, check):
            result = json.loads(base64.b64decode(reply['body']))
            if result.get('ok') is True and (route == check or _valid_jwt(result.get('token', ''))):
                return reply, True
            return _response(1, 401), False
        return reply, False

    async def _request(self, msg: dict) -> dict:
        rid = msg['id']
        path, method = msg.get('path'), msg.get('method')
        if method not in ('GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE'):
            return _response(rid, 405)
        if not isinstance(path, str) or not path.startswith('/v1/') or '#' in path or not path.isprintable():
            return _response(rid, 400)
        if len(path) > 16384:
            return _response(rid, 414)
        url = httpx.URL('https://instance.invalid' + path)
        # Check the decoded path that ASGITransport actually gives the router.
        route = url.path
        if (not route.startswith('/v1/') or not route.isprintable() or '\\' in route or '//' in route
                or any(part in ('.', '..') for part in route.split('/'))):
            return _response(rid, 400)
        if any(route == prefix or route.startswith(prefix + '/') for prefix in _LOCAL):
            return _response(rid, 403)
        raw = msg.get('headers', {})
        if not isinstance(raw, dict):
            return _response(rid, 400)
        headers = {}
        for key, value in raw.items():
            name = key.lower()
            if name not in _REQUEST_HEADERS:
                continue
            if name in headers or not isinstance(value, str) or not value.isascii() or not value.isprintable():
                return _response(rid, 400)
            headers[name] = value
        public = (method, route) in _PUBLIC
        if public:
            headers.pop('authorization', None)
        else:
            auth = headers.get('authorization', '')
            if not auth.startswith('Bearer ') or not _valid_jwt(auth[7:]):
                return _response(rid, 401)
        body = msg.get('body', '')
        if not isinstance(body, str):
            return _response(rid, 400)
        if (public and len(body) > 65536) or len(body) > _MAX_MESSAGE or _size(msg) > _MAX_MESSAGE:
            return _response(rid, 413)
        request = httpx.Request(method, url, headers=headers, content=base64.b64decode(body, validate=True))
        # ASGITransport buffers the entire response. Stop file streams before
        # they exceed the base64 payload budget, even without Content-Length.
        size = 0

        async def bounded_app(scope, receive, send):
            async def limited_send(event):
                nonlocal size
                size += len(event.get('body', b''))
                if size > _MAX_MESSAGE * 3 // 4:
                    raise OverflowError
                await send(event)
            await self.app(scope, receive, limited_send)

        try:
            transport = httpx.ASGITransport(app=bounded_app, client=_CLIENT)
            response = await transport.handle_async_request(request)
        except Exception:
            return _response(rid, 413 if size > _MAX_MESSAGE * 3 // 4 else 500)
        if response.headers.get('content-encoding', 'identity') != 'identity':
            await response.aclose()
            return _response(rid, 502)
        headers = {k: v for k, v in response.headers.items() if k in _RESPONSE_HEADERS}
        reply = _response(rid, response.status_code, headers)
        if _size(reply) + 4 * ((size + 2) // 3) > _MAX_MESSAGE:
            await response.aclose()
            return _response(rid, 413)
        reply['body'] = base64.b64encode(await response.aread()).decode('ascii')
        return reply

    async def _frame(self, data: str) -> None:
        # The global socket accepts only a JWT auth frame followed by small
        # control messages. Never pass a machine token to its dual-mode auth.
        if not isinstance(data, str) or len(data) > 65536:
            await self._disconnect()
            await self.send({'type': 'ws-close'})
            return
        if self._ws is None or self._ws.done():
            try:
                frame = json.loads(data)
            except (ValueError, RecursionError):
                frame = None
            token = frame.get('token') if isinstance(frame, dict) and frame.get('type') == 'auth' else None
            if not isinstance(token, str) or not _valid_jwt(token):
                await self.send({'type': 'auth-expired'})
                return
            self._incoming = asyncio.Queue(maxsize=16)
            self._incoming.put_nowait({'type': 'websocket.connect'})
            self._ws = asyncio.create_task(self._events(self._incoming, token))
        if self._incoming.full():
            await self._disconnect()
            await self.send({'type': 'ws-close'})
            return
        self._incoming.put_nowait({'type': 'websocket.receive', 'text': data})

    async def _events(self, incoming: asyncio.Queue, token: str) -> None:
        scope = {'type': 'websocket', 'asgi': {'version': '3.0'}, 'scheme': 'wss', 'http_version': '1.1',
                 'path': '/v1/ws', 'raw_path': b'/v1/ws', 'query_string': b'', 'headers': [], 'subprotocols': [],
                 'server': ('instance.invalid', 443), 'client': _CLIENT, 'root_path': ''}

        async def emit(event):
            if event['type'] == 'websocket.send' and self._incoming is incoming:
                packet = {'type': 'ws', 'data': event['text']}
                if not _valid_jwt(token) or _size(packet) > _MAX_MESSAGE:
                    raise ConnectionError('Invalid stream')
                await self.send(packet)

        try:
            await self.app(scope, incoming.get, emit)
        except Exception:
            pass  # Expose only the close signal to the peer.
        finally:
            if self._incoming is incoming:
                await self.send({'type': 'ws-close' if _valid_jwt(token) else 'auth-expired'})

    async def _disconnect(self) -> None:
        if self._ws is None:
            return
        task, incoming = self._ws, self._incoming
        self._ws = self._incoming = None
        # Let the route unsubscribe and release its own pending queue reader.
        while not incoming.empty():
            incoming.get_nowait()
        incoming.put_nowait({'type': 'websocket.disconnect', 'code': 1000})
        try:
            await asyncio.wait_for(task, timeout=1)
        except TimeoutError:
            pass

    async def close(self) -> None:
        self._closed = True
        tasks = list(self._requests.values())
        for task in tasks:
            task.cancel()
        self._requests.clear()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._disconnect()
