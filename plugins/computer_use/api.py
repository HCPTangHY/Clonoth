"""Authenticated plugin endpoints for local hosting and device consent."""
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from engine.faces.routes import static_router
from supervisor.admin_api import require_admin_token
from .manager import ComputerUse, Settings


class RequestGrant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(min_length=1, max_length=256)
    worker_id: str = Field(min_length=1, max_length=128)
    mode: Literal["observe", "control"]


def mount(routes, service: ComputerUse):
    api = APIRouter(dependencies=[Depends(require_admin_token)])

    @api.get("/status")
    async def status():
        return await service.status()

    @api.post("/grant")
    async def grant(body: RequestGrant):
        try:
            await service.authorize(**body.model_dump())
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return await service.status()

    @api.post("/revoke")
    async def revoke():
        await service.revoke()
        return await service.status()

    @api.post("/start")
    async def start():
        try:
            service.start()
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return await service.status()

    @api.post("/stop")
    async def stop():
        service.stop()
        return await service.status()

    @api.put("/config")
    async def configure(body: Settings):
        try:
            service.save(body)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        except OSError as exc:
            raise HTTPException(500, "无法保存截图设置。") from exc
        return await service.status()

    routes.register(api, description="计算机操作与会话授权")
    files = APIRouter()
    files.include_router(static_router(Path(__file__).parent / "web"), prefix="/web")
    routes.register(files, description="计算机操作设置页")
