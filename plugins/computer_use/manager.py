"""Device ownership and short-lived grants. Only screenshot preferences persist."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import subprocess
import sys
from dataclasses import dataclass
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from supervisor.remote_workers import RemoteControlRejected, RemoteWorkerConfig
from .worker.tools import TOOLS


_CU_NODES = frozenset({"bootstrap.coder", "bootstrap.executor"})

# Only show locally defined guidance, never text supplied by a remote worker.
_CONSENT_ERRORS = {
    "declined": "目标电脑已拒绝本次授权。",
    "timeout": "确认已超时。请重新申请，并在 30 秒内到目标电脑确认。",
    "hotkey_busy": "紧急停止键 Ctrl+Alt+F11 已被占用。请关闭占用它的程序或其他 Clonoth 实例后重试。",
    "hotkey_failed": "Windows 无法注册紧急停止键 Ctrl+Alt+F11。请检查快捷键设置后重试。",
    "window_unavailable": "Windows 无法显示授权窗口。请解锁目标电脑，回到已登录的桌面后重试。",
    "stop_unavailable": "无法显示紧急停止栏，本次未授权。请检查目标电脑的桌面和显示器。",
    "windows_unavailable": "无法加载 Windows 授权组件。请检查目标电脑的 pywin32 安装或重新解压完整包。",
    "monitor_unavailable": "所选显示器未连接。请在「设置 → 计算机操作」中选择「自动跟随主屏」后重试。",
    "terminal_unavailable": "请在目标电脑的前台交互终端中启动 Worker。",
    "device_busy": "目标电脑已有确认请求，请先结束该请求。",
    "invalid_request": "无法核对设备或会话信息，请重新连接目标电脑。",
    "cancelled": "目标电脑已取消本次授权。",
}


class Settings(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    monitor: int = Field(default=0, ge=0)
    format: Literal["jpeg", "png"] = "jpeg"
    quality: int = Field(default=80, ge=40, le=95)
    max_width: int = Field(default=1440, ge=640, le=3840)
    mark_cursor: bool = True
    after_action: bool = True
    delay_ms: int = Field(default=500, ge=0, le=3000)


@dataclass(frozen=True)
class Grant:
    session_id: str
    worker_id: str
    mode: str
    connection: str
    epoch: str
    generation: int


class ComputerUse:
    definitions = TOOLS

    def __init__(self, broker, execution, desktop_url):
        self.broker = broker
        self.execution = execution
        self.url = desktop_url
        self.path = broker.workspace_root / "data" / "computer_use.yaml"
        self.config = Settings()
        self.error = ""
        if self.path.exists():
            try:
                self.config = Settings.model_validate(yaml.safe_load(self.path.read_text(encoding="utf-8")))
            except (OSError, ValueError, yaml.YAMLError):
                self.error = "无法读取截图设置，请检查配置或重新保存。"
        self.local_id = "desktop-" + secrets.token_hex(12)
        self.process = None
        self.grant = self.pending = None
        self.loop = None
        self.closed = False
        self.unsubscribe = execution.subscribe(self._on_event)
        broker.policies["computer"] = self

    def _on_event(self, event):
        current = self.grant or self.pending
        if current and event["kind"] in {"session_removed", "session_cancelled"} and event["session_id"] == current.session_id:
            self._expire(current)

    def _expire(self, current):
        # Session changes and plugin unload may originate outside the HTTP loop.
        if current not in (self.grant, self.pending):
            return
        self.grant = self.pending = None
        if self.loop and self.loop.is_running():
            self.loop.call_soon_threadsafe(lambda: asyncio.create_task(
                self.broker.invalidate(current.connection, current.epoch)))

    def disconnected(self, connection_id):
        current = self.grant or self.pending
        if current and current.connection == connection_id:
            self.grant = self.pending = None

    def access(self, context):
        grant = self.grant
        if not grant or self.closed:
            return None
        session = self.execution.remote_task_session(context, _CU_NODES)
        if session != (grant.session_id, grant.generation) or self.grant is not grant:
            return None
        names = {name for name, spec in TOOLS.items() if spec["read_only"] or grant.mode == "control"}
        return grant.connection, grant.epoch, names, grant.session_id

    def _session(self, sid):
        info = self.execution.session_info(sid)
        if info["is_child"] or sid != info["session_id"]:
            raise ValueError("请在主会话中授权。")
        return info["generation"]

    async def authorize(self, session_id, worker_id, mode):
        if self.closed or self.pending or self.grant:
            raise ValueError("已有授权或确认请求，请先撤销。")
        worker = self.broker.workers_by_id.get(worker_id)
        if not worker or worker.namespace != "computer" or mode not in {"observe", "control"}:
            raise ValueError("设备未连接或授权类型无效。")
        self.loop = asyncio.get_running_loop()
        pending = Grant(session_id, worker_id, mode, worker.connection_id, secrets.token_hex(16), self._session(session_id))
        self.pending = pending
        try:
            accepted = await self.broker.control(worker.connection_id, {
                "session_id": session_id, "scope": pending.epoch, "mode": mode,
                "config": self.config.model_dump() if worker_id == self.local_id else {},
            })
            if self.pending is not pending or self.closed or self._session(session_id) != pending.generation:
                raise ValueError("会话或设备连接已变化，请刷新后重新申请。")
            if not accepted:
                raise ValueError("未收到设备确认。请检查设备连接和目标电脑上的确认窗口。")
            self.grant, self.pending = pending, None
        except RemoteControlRejected as exc:
            detail = _CONSENT_ERRORS.get(str(exc), "目标电脑无法完成确认。请查看设备端日志。")
            raise ValueError(detail) from exc
        finally:
            if self.pending is pending:
                await self.revoke()

    async def revoke(self):
        current = self.grant or self.pending
        if current:
            self.grant = self.pending = None
            await self.broker.invalidate(current.connection, current.epoch)

    def _check_process(self):
        if self.process and self.process.poll() is not None:
            if self.process.returncode:
                self.error = f"本机进程退出，退出码 {self.process.returncode}。请检查桌面环境和依赖。"
            self.process = None
            self.broker.local_configs.pop(self.local_id, None)

    def start(self):
        self._check_process()
        if self.closed or not self.url:
            raise ValueError("本机进程需要桌面端。")
        if self.process:
            return
        self.error = ""
        token = secrets.token_urlsafe(32)
        self.broker.local_configs[self.local_id] = RemoteWorkerConfig(
            self.local_id, True, hashlib.sha256(token.encode()).hexdigest(), {"computer"}, {}, 1, False)
        try:
            env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("CLONOTH_", "PYTHON"))}
            self.process = subprocess.Popen(
                [sys.executable, "-B", "-X", "utf8", "-m", "plugins.computer_use.worker", "--managed"],
                cwd=self.broker.workspace_root, env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            with self.process.stdin as pipe:
                pipe.write(json.dumps({"token": token, "url": self.url, "id": self.local_id}).encode() + b"\n")
        except OSError as exc:
            self.stop()
            raise ValueError("启动本机进程失败。") from exc

    def stop(self):
        self.broker.local_configs.pop(self.local_id, None)
        current = self.grant or self.pending
        if current and current.worker_id == self.local_id:
            self._expire(current)
        process, self.process = self.process, None
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.unsubscribe()
        if self.broker.policies.get("computer") is self:
            self.broker.policies["computer"] = None
        current = self.grant or self.pending
        if current:
            self._expire(current)
        self.stop()

    def save(self, config):
        if not self.url or self.closed:
            raise ValueError("仅支持在桌面端修改本机设置。")
        current = self.grant or self.pending
        if current and current.worker_id == self.local_id:
            raise ValueError("请先撤销本机授权再修改截图设置。")
        temp = self.path.parent / "temp" / f"computer-use-{secrets.token_hex(8)}.yaml"
        temp.parent.mkdir(parents=True, exist_ok=True)
        try:
            temp.write_text(yaml.safe_dump(config.model_dump()), encoding="utf-8")
            os.replace(temp, self.path)
        finally:
            temp.unlink(missing_ok=True)
        self.config, self.error = config, ""

    async def status(self):
        self._check_process()
        devices = []
        for worker in await self.broker.list_workers():
            if worker["namespace"] != "computer" or worker["stale"]:
                continue
            displays = worker["capabilities"].get("displays", [])
            devices.append({"id": worker["worker_id"], "name": worker["worker_name"],
                            "local": worker["worker_id"] == self.local_id,
                            "displays": displays if isinstance(displays, list) else []})
        grant = self.grant
        return {"desktop": bool(self.url), "local_id": self.local_id if self.url else "",
                "running": self.process is not None, "error": self.error, "devices": devices,
                "config": self.config.model_dump(), "grant": None if grant is None else {
                    "worker_id": grant.worker_id, "session_id": grant.session_id, "mode": grant.mode}}
