"""Authenticated device inventory, enrollment controls and ordinary Session policy."""
from __future__ import annotations

from typing import Annotated, Literal

from fastapi import Body, Depends, FastAPI, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from .admin_api import require_admin_token


class _Command(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')


class _Settings(_Command):
    action: Literal['settings']
    enabled: bool | None = None
    default_mode: Literal['session', 'global'] | None = None


class _Rotate(_Command):
    action: Literal['rotate']


class _Disconnect(_Command):
    action: Literal['disconnect', 'revoke']
    worker_id: str


class _Update(_Command):
    action: Literal['update']
    worker_id: str
    revision: str
    mode: Literal['session', 'global', 'disabled']
    disabled_tools: list[str] = Field(max_length=1024)
    max_concurrency: int = Field(ge=1, le=128)


class _Override(_Command):
    mode: Literal['inherit', 'custom', 'disabled']
    workers: list[str] = Field(default_factory=list, max_length=128)


def install_worker_settings(app: FastAPI) -> None:
    broker = app.state.remote_workers
    state = app.state.state
    directory = broker.directory
    auth = [Depends(require_admin_token)]

    @app.get('/v1/remote/devices', dependencies=auth)
    async def devices(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return directory.describe(broker.workers_by_id)

    @app.post('/v1/admin/remote-workers', dependencies=auth)
    async def manage(response: Response, body: Annotated[_Settings | _Rotate | _Disconnect | _Update,
                                                       Body(discriminator='action')]):
        response.headers['Cache-Control'] = 'no-store'
        try:
            if isinstance(body, _Rotate):
                return {'ok': True, 'token': directory.rotate()}
            if isinstance(body, _Settings):
                # Older clients send both fields. New clients only update the field they edited.
                changes = body.model_dump(exclude={'action'}, exclude_unset=True)
                if not changes or None in changes.values():
                    raise HTTPException(400, '请指定有效的设备接入设置。')
                directory.configure(**changes)
            else:
                await broker.manage_device(**body.model_dump())
        except OSError:
            raise HTTPException(500, '设备配置写入失败。') from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        return {'ok': True}

    path = '/v1/sessions/{session_id}/remote_worker_override'

    @app.get(path, dependencies=auth)
    async def read(session_id: str):
        try:
            return state.get_session_remote_worker_override(session_id)
        except ValueError:
            raise HTTPException(404, '会话不可用。') from None

    @app.put(path, dependencies=auth)
    async def update(session_id: str, body: _Override):
        if bool(body.workers) != (body.mode == 'custom'):
            raise HTTPException(400, '仅自定义模式需要指定设备。')
        namespaces = set()
        for wid in body.workers:
            row = directory.records.get(wid)
            if not row or row['revoked'] or row['mode'] == 'disabled':
                raise HTTPException(409, '设备不可用。')
            if row['namespace'] in namespaces:
                raise HTTPException(409, '同一命名空间只能选择一台设备。')
            namespaces.add(row['namespace'])
        try:
            owner = state.execution_runtime.session_info(session_id)['session_id']
            result = state.set_session_remote_worker_override(owner, body.model_dump())
        except ValueError:
            raise HTTPException(404, '会话不可用。') from None
        except OSError:
            raise HTTPException(500, '会话配置写入失败。') from None
        await broker.policy_changed(session_id=owner)
        return result

    @app.delete(path, dependencies=auth)
    async def reset(session_id: str):
        return await update(session_id, _Override(mode='inherit'))
