"""On-demand, authenticated session transfer. No engine hooks or background scans."""
from __future__ import annotations

import asyncio
import secrets
import tempfile
import time
import zipfile
import zlib
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from . import archive

PLUGIN_META = {
    'handler_class': 'SessionTransfer', 'hook_points': [], 'wants_context': True,
    'description': '导出各渠道会话，将会话包导入为独立的 Web 会话。', 'author': 'core',
    'web': {'slots': [
        {'slot_id': 'session_transfer.import', 'slot': 'session_browser_actions', 'script': {'file': 'web/import.js'}},
        {'slot_id': 'session_transfer.export', 'slot': 'session_item_actions', 'script': {'file': 'web/export.js'}},
        {'slot_id': 'session_transfer.browser_export', 'slot': 'session_browser_item_actions', 'script': {'file': 'web/export.js'}},
    ]},
}


class SessionTransfer:
    name = 'session_transfer'
    priority = 100

    def __init__(self, ctx=None):
        self._pending: dict[str, tuple[float, _Download]] = {}
        self._building = 0
        self._closed = False
        routes = ctx.contributions.get('routes') if ctx and ctx.contributions else None
        if routes is None:
            return
        from supervisor.admin_api import require_admin_token

        router = APIRouter(dependencies=[Depends(require_admin_token)])
        router.add_api_route('/{session_id}/export', export_session, methods=['GET'])
        router.add_api_route('/{session_id}/export', self.issue_download, methods=['POST'])
        router.add_api_route('/import', import_session, methods=['POST'])
        routes.register(router, mount='sessions', description='会话导入导出')

        # Only this exact form endpoint accepts a single-use grant instead of a Bearer header.
        public = APIRouter()
        public.add_api_route('/download', self.download, methods=['POST'])
        routes.register(public, public=True, description='凭一次性下载凭证领取已生成的会话包')

    def _expire(self, ticket: str):
        grant = self._pending.pop(ticket, None)
        if grant:
            grant[1].file.close()

    def teardown(self):
        self._closed = True
        for ticket in list(self._pending):
            self._expire(ticket)

    async def issue_download(self, session_id: str, request: Request, attachments: bool = True, children: bool = True):
        from supervisor.admin_api import get_web_auth

        # Bound both the in-flight builds and unclaimed archives before allocating disk space.
        if self._building + len(self._pending) >= 2:
            raise HTTPException(429, '正在准备或待领取的会话包过多，请稍后重试。')
        self._building += 1
        try:
            result = await run_in_threadpool(export_session, session_id, request, attachments, children)
        finally:
            self._building -= 1
        try:
            if self._closed:
                raise HTTPException(409, '导出已取消。')
            ttl = 30.0
            if request.state.auth_kind == 'jwt':
                auth = get_web_auth()
                payload = auth.verify_jwt(request.headers['authorization'][7:].strip()) if auth else None
                if not payload or (ttl := min(ttl, payload['exp'] - time.time())) <= 0:
                    raise HTTPException(401, '登录已过期，请重新登录。')
            ticket = secrets.token_urlsafe(32)
            self._pending[ticket] = (time.monotonic() + ttl, result)
            asyncio.get_running_loop().call_later(ttl, self._expire, ticket)
            return JSONResponse({'ticket': ticket}, headers={'Cache-Control': 'no-store'})
        except BaseException:
            result.file.close()
            raise

    async def download(self, request: Request):
        if request.headers.get('content-type', '').split(';')[0] != 'application/x-www-form-urlencoded':
            raise HTTPException(401, '下载凭证无效。')
        body = b''
        async for chunk in request.stream():
            if len(body) + len(chunk) > 128:
                raise HTTPException(400, '下载请求无效。')
            body += chunk
        field, _, ticket = body.decode('latin-1').partition('=')
        grant = self._pending.pop(ticket, None) if field == 'ticket' else None
        if not grant:
            raise HTTPException(401, '下载凭证无效。')
        expires, result = grant
        if expires <= time.monotonic():
            result.file.close()
            raise HTTPException(401, '下载凭证已过期。')
        return result


def _temp(st) -> Path:
    directory = st.workspace_root / 'data/temp'
    directory.mkdir(parents=True, exist_ok=True)
    return directory


class _Download(StreamingResponse):
    def __init__(self, file, sid):
        self.file = file
        size = file.tell()
        file.seek(0)
        super().__init__(iter(lambda: file.read(archive.CHUNK), b''), media_type='application/zip', headers={
            'X-Accel-Buffering': 'no', 'X-Content-Type-Options': 'nosniff',
            'Content-Length': str(size), 'Cache-Control': 'no-store',
            'Content-Disposition': f'attachment; filename="session-{sid[:12]}.clonoth"',
        })

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.file.close()


def export_session(session_id: str, request: Request, attachments: bool = True, children: bool = True):
    st = request.app.state.state
    output = tempfile.TemporaryFile(dir=_temp(st))
    try:
        archive.export_bundle(st, session_id, attachments, children, output)
        return _Download(output, session_id)
    except (ValueError, RecursionError) as exc:
        output.close()
        raise HTTPException(422, '源会话记录格式异常，无法导出。') from exc
    except BaseException:
        output.close()
        raise


async def import_session(request: Request, entry_node_id: str = ''):
    st = request.app.state.state

    def configure(info):
        # Never trust a node ID supplied by the archive itself.
        if entry_node_id:
            try:
                info.entry_node_id = st.validate_entry_node(entry_node_id)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc

    directory = _temp(st)
    # Raw request body: never let a multipart parser spool an unbounded file in /tmp.
    with tempfile.TemporaryFile(dir=directory) as stream:
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > archive.MAX_BYTES:
                raise HTTPException(413, '会话包超过 512 MiB。')
            if chunk:
                await run_in_threadpool(stream.write, chunk)
        try:
            return await run_in_threadpool(archive.import_bundle, st, stream, directory, configure=configure)
        except (zipfile.BadZipFile, zlib.error, EOFError, ValueError, KeyError, TypeError,
                OverflowError, RecursionError, NotImplementedError) as exc:
            raise HTTPException(400, '会话包损坏、内容不完整或格式不受支持。') from exc
