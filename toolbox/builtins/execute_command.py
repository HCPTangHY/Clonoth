"""execute_command — shell command execution (policy + approval guarded)."""
from __future__ import annotations

import asyncio
import time
from typing import Any

from clonoth_runtime import get_float, get_int, load_runtime_config

from ..context import ToolContext
from .._common import (
    cleanup_subprocess,
    communicate_bounded,
    decode_process_output,
    request_guard,
    safe_subprocess_env,
)
from .. import shells


def _error_response(message: Any, **extra: Any) -> dict[str, Any]:
    # [AutoC 2026-05-31] Why: execute_command failures must remain readable after
    # the engine starts preferring data.result. How: store the error message both in
    # error and in data.result, with optional flags such as cancelled in data and at
    # the top level when callers still inspect them. Purpose: keep cancellation and
    # timeout behavior compatible with the unified ok/data/error schema.
    text = str(message)
    payload: dict[str, Any] = {"ok": False, "error": text, "data": {"result": f"ERROR: {text}"}}
    if extra:
        payload.update(extra)
        payload["data"].update(extra)
    return payload


def _async_cancel_marked(ctx: ToolContext) -> bool:
    """检查当前 execute_command 调用是否被异步工具取消标记命中。

    [AutoC 2026-09-02] Why: 异步托管后 supervisor 的 task 级取消检查已不适用，
    取消意图挂在 async_id 上。How: 通过 ToolContext 快照携带的 _async_id 属性
    查询 engine 的取消登记表；engine 进程外（或标记缺失）一律返回 False。
    Purpose: execute_command 的 0.2s 轮询循环同时感知 task 级取消与异步工具级取消。
    """
    async_id = getattr(ctx, "_async_id", "")
    if not async_id:
        return False
    try:
        from engine.inference.async_tools import is_async_tool_cancelled
    except Exception:
        return False
    return is_async_tool_cancelled(async_id)


async def execute_command(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    command = str(args.get("command", "")).strip()

    runtime_cfg = load_runtime_config(ctx.workspace_root)
    default_timeout_sec = get_float(
        runtime_cfg,
        "meta.execute_command.default_timeout_sec",
        90.0,   # 配置优先；未配置时默认 90s（原 60s 对 pytest/npm 等偏短）
        min_value=1.0,
        max_value=3600.0,
    )
    max_output_chars = get_int(
        runtime_cfg,
        "meta.execute_command.max_output_chars",
        8000,
        min_value=1000,
        max_value=200_000,
    )

    timeout_raw = args.get("timeout_sec")
    try:
        timeout_sec = float(timeout_raw) if timeout_raw is not None else float(default_timeout_sec)
    except Exception:
        timeout_sec = float(default_timeout_sec)

    # Resolve before approval so an unavailable shell fails without asking a human.
    try:
        shell = shells.resolve(args.get("shell"))
    except shells.ShellUnavailable as e:
        return _error_response(e)

    # Guard parameters mirror the registry's guard_params (raw values, "shell"
    # only when supplied) so the preflight approval hands off without a second
    # prompt. Policy sees the shell because "shizuku" changes the identity that
    # runs the command.
    guard_params: dict[str, Any] = {"command": command}
    if "shell" in args:
        guard_params["shell"] = args.get("shell")
    _op, err = await request_guard(ctx, "execute_command", guard_params)
    if err is not None:
        return _error_response(err.get("error", "denied"), cancelled=bool(err.get("cancelled", False)))

    if await ctx.check_cancelled():
        return _error_response("task cancelled", cancelled=True)

    max_stream_bytes = min(max(max_output_chars * 4, 256 * 1024), 2 * 1024 * 1024)
    proc: asyncio.subprocess.Process | None = None
    waiter: asyncio.Task[Any] | None = None
    try:
        mode, target = shells.build_launch(shell, command)
        spawn_kwargs: dict[str, Any] = {
            "cwd": str(ctx.effective_workspace),
            # Commands are non-interactive. The Windows worker uses its stdin for shutdown.
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "env": safe_subprocess_env(),
            # POSIX: own session so kill_process_group reaches grandchildren.
            # Ignored on Windows, where taskkill /T walks the tree instead.
            "start_new_session": True,
        }
        if mode == "shell":
            proc = await asyncio.create_subprocess_shell(target, **spawn_kwargs)
        else:
            proc = await asyncio.create_subprocess_exec(*target, **spawn_kwargs)
        waiter = asyncio.create_task(
            communicate_bounded(
                proc,
                max_stdout_bytes=max_stream_bytes,
                max_stderr_bytes=max_stream_bytes,
            )
        )
        started = time.monotonic()
        try:
            while True:
                done, _pending = await asyncio.wait({waiter}, timeout=0.2)
                if waiter in done:
                    stdout_bytes, stderr_bytes, out_trunc, err_trunc = waiter.result()
                    break
                if await ctx.check_cancelled() or _async_cancel_marked(ctx):
                    await cleanup_subprocess(proc, waiter, wait_timeout=5.0)
                    return _error_response("task cancelled", cancelled=True)
                if time.monotonic() - started >= timeout_sec:
                    await cleanup_subprocess(proc, waiter, wait_timeout=5.0)
                    return _error_response(f"timeout after {timeout_sec}s")
        except asyncio.CancelledError:
            await cleanup_subprocess(proc, waiter, wait_timeout=1.5)
            raise

        stdout_text = decode_process_output(stdout_bytes)
        stderr_text = decode_process_output(stderr_bytes)
        out = (stdout_text or "") + ("\n" + stderr_text if stderr_text else "")
        if len(out) > max_output_chars:
            out = out[:max_output_chars] + "\n...<truncated>"
        elif out_trunc or err_trunc:
            out = out + "\n...<truncated>"
        rc = int(proc.returncode or 0)
        return {
            "ok": True,
            "data": {"result": f"returncode={rc}\n{out}", "returncode": rc, "output": out, "shell": shell.name},
        }
    except Exception as e:
        if proc is not None:
            await cleanup_subprocess(proc, waiter, wait_timeout=1.5)
        return _error_response(e)
