from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from ._credentials import Credentials
from ._transport import connect, target

ToolFunc = Callable[[dict[str, Any]], Awaitable[dict[str, Any]] | dict[str, Any]]

logger = logging.getLogger(__name__)


class _CredentialError(RuntimeError):
    """Fail closed after enrolment instead of repeatedly presenting the join key."""


class ControlRejected(Exception):
    """A device refusal with a short reason code, never an exception traceback."""


@dataclass
class ToolDef:
    name: str
    description: str
    input_schema: dict[str, Any]
    func: ToolFunc
    timeout_sec: float = 30.0
    stateful: bool = False


@dataclass
class RemoteWorker:
    worker_id: str
    namespace: str
    token: str = field(default="", repr=False)
    worker_name: str = ""
    max_concurrency: int = 1
    heartbeat_interval_sec: float = 15.0
    capabilities: dict[str, Any] = field(default_factory=dict)
    tools: dict[str, ToolDef] = field(default_factory=dict)
    on_control: Callable[[dict], Awaitable[bool]] | None = None
    on_disconnect: Callable[[], None] | None = None
    authorize: Callable[[str, dict], bool] | None = None
    credential_path: str | Path | None = None

    def tool(
        self,
        name: str,
        description: str,
        input_schema: dict[str, Any] | None = None,
        *,
        timeout_sec: float = 30.0,
        stateful: bool = False,
    ) -> Callable[[ToolFunc], ToolFunc]:
        # [AutoC 2026-08-01] Provide a decorator registration API for worker tools.
        # Why: remote workers should be small scripts that declare capabilities next
        # to the implementation. How: store ToolDef metadata on the RemoteWorker
        # instance and return the original function. Purpose: worker authors can use
        # @worker.tool(...) without writing protocol boilerplate.
        def deco(func: ToolFunc) -> ToolFunc:
            self.tools[name] = ToolDef(
                name=name,
                description=description,
                input_schema=input_schema or {"type": "object", "properties": {}, "required": []},
                func=func,
                timeout_sec=timeout_sec,
                stateful=stateful,
            )
            return func
        return deco

    def _hello(self) -> dict[str, Any]:
        return {
            "type": "hello",
            "protocol_version": 1,
            "worker_id": self.worker_id,
            "worker_name": self.worker_name or self.worker_id,
            "namespace": self.namespace,
            "max_concurrency": self.max_concurrency,
            "heartbeat_interval_sec": self.heartbeat_interval_sec,
            "capabilities": dict(self.capabilities),
            "tools": [
                {
                    "name": t.name,
                    "description": t.description,
                    "input_schema": t.input_schema,
                    "timeout_sec": t.timeout_sec,
                    "stateful": t.stateful,
                }
                for t in self.tools.values()
            ],
        }

    async def run(self, supervisor_url: str) -> None:
        base, identity = target(supervisor_url)
        token = self.token
        if not token or token.startswith("cln_join_"):
            # Keep the relay scope separate from direct URLs on the relay host.
            origin = "cln3:" + base if identity else base
            credentials = Credentials(origin, self.worker_id, self.namespace, self.credential_path)
            token = credentials.load(token)
            self.token = ""
        delay = 1.0
        while True:
            try:
                async with connect(base, identity, token) as ws:
                    await ws.send(json.dumps(self._hello(), ensure_ascii=False))
                    ack = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
                    if ack.get("type") != "hello_ack" or ack.get("accepted") is not True:
                        raise PermissionError("Worker registration rejected")
                    if token.startswith("cln_join_"):
                        try:
                            token = credentials.save(ack.get("device_token"))
                        except (ValueError, OSError) as exc:
                            raise _CredentialError("Could not save Worker device credential; stopping") from exc
                    logger.info("remote worker connected: worker_id=%s namespace=%s", self.worker_id, self.namespace)
                    delay = 1.0
                    await self._serve(ws)
            except _CredentialError:
                raise
            except ImportError as exc:
                if identity:
                    raise ImportError("Install clonoth-remote-worker[relay] for cln3 addresses") from exc
                raise
            except Exception as exc:
                # A peer-controlled exception or close reason can contain credentials.
                logger.warning("remote worker disconnected (%s)", type(exc).__name__)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)

    async def _serve(self, ws: Any) -> None:
        running: dict[str, asyncio.Task[None]] = {}
        control: asyncio.Task | None = None

        async def handle_control(frame: dict) -> None:
            reply = {"type": "control_ack", "id": frame["id"], "ok": False}
            try:
                reply["ok"] = await self.on_control(frame["payload"]) is True
            except ControlRejected as exc:
                reply["reason"] = str(exc)
            except Exception:
                logger.exception("worker control request failed")
                reply["reason"] = "worker_error"
            await self._send_result(ws, reply)

        async def heartbeat_loop() -> None:
            while True:
                await asyncio.sleep(max(1.0, float(self.heartbeat_interval_sec or 15.0)))
                await ws.send(json.dumps({
                    "type": "heartbeat",
                    "worker_id": self.worker_id,
                    "running_calls": len(running),
                    "time": time.time(),
                }, ensure_ascii=False))

        heartbeat_task = asyncio.create_task(heartbeat_loop())
        try:
            async for raw in ws:
                msg = json.loads(raw)
                typ = msg.get("type")
                if typ == "control" and self.on_control is not None:
                    # A new control request supersedes both pending approval and live work.
                    for task in tuple(running.values()):
                        task.cancel()
                    if control is not None and not control.done():
                        control.cancel()
                    await asyncio.gather(*running.values(), *([control] if control else []), return_exceptions=True)
                    control = asyncio.create_task(handle_control(msg))
                elif typ == "tool_call":
                    call_id = str(msg.get("call_id") or uuid.uuid4())
                    if len(running) >= max(1, int(self.max_concurrency or 1)):
                        await self._send_result(ws, {
                            "type": "tool_result",
                            "call_id": call_id,
                            "ok": False,
                            "error": "worker concurrency limit reached",
                            "data": {"result": "ERROR: worker concurrency limit reached"},
                        })
                        continue
                    task = asyncio.create_task(self._handle_call(ws, msg))
                    running[call_id] = task
                    task.add_done_callback(lambda _t, cid=call_id: running.pop(cid, None))
                elif typ == "cancel_tool_call":
                    call_id = str(msg.get("call_id") or "")
                    task = running.get(call_id)
                    if task:
                        task.cancel()
                        await ws.send(json.dumps({"type": "tool_cancelled", "call_id": call_id, "ok": True}, ensure_ascii=False))
                elif typ == "heartbeat_ack":
                    continue
        finally:
            heartbeat_task.cancel()
            if control is not None:
                control.cancel()
            if self.on_disconnect is not None:
                self.on_disconnect()
            for task in running.values():
                task.cancel()
            await asyncio.gather(*running.values(), heartbeat_task, *([control] if control else []), return_exceptions=True)

    async def _send_result(self, ws: Any, payload: dict[str, Any]) -> None:
        await ws.send(json.dumps(payload, ensure_ascii=False, default=str))

    async def _handle_call(self, ws: Any, msg: dict[str, Any]) -> None:
        call_id = str(msg.get("call_id") or "")
        tool_name = str(msg.get("tool_name") or "")
        args = msg.get("arguments") if isinstance(msg.get("arguments"), dict) else {}
        tool = self.tools.get(tool_name)
        if tool is None:
            await self._send_result(ws, {
                "type": "tool_result",
                "call_id": call_id,
                "ok": False,
                "error": f"unknown tool: {tool_name}",
                "data": {"result": f"ERROR: unknown tool: {tool_name}"},
            })
            return

        started = time.monotonic()
        try:
            if self.authorize is not None and not self.authorize(tool_name, msg.get("context") or {}):
                raise PermissionError("worker authorization required")
            result = tool.func(args)
            if inspect.isawaitable(result):
                result = await asyncio.wait_for(result, timeout=tool.timeout_sec)
            if not isinstance(result, dict):
                result = {"ok": True, "data": {"result": str(result), "value": result}}
            result.setdefault("type", "tool_result")
            result.setdefault("call_id", call_id)
            result.setdefault("ok", True)
            result.setdefault("data", {})
            result["elapsed_ms"] = round((time.monotonic() - started) * 1000, 1)
            await self._send_result(ws, result)
        except asyncio.CancelledError:
            await self._send_result(ws, {
                "type": "tool_result",
                "call_id": call_id,
                "ok": False,
                "cancelled": True,
                "error": "cancelled",
                "data": {"result": "ERROR: cancelled"},
            })
        except Exception as exc:
            await self._send_result(ws, {
                "type": "tool_result",
                "call_id": call_id,
                "ok": False,
                "error": str(exc),
                "data": {"result": f"ERROR: {exc}"},
                "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
            })


__all__ = ["RemoteWorker", "ToolDef", "ToolFunc"]
