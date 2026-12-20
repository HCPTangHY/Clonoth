"""Shared utilities and constants for built-in tools."""
from __future__ import annotations

import asyncio
import contextlib
import json
import locale
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

from clonoth_runtime import classify_path, load_policy_config, parse_extra_roots

from .context import APPROVAL_FAILURE_STATUSES, ToolContext


# ---------------------------------------------------------------------------
#  Process management
# ---------------------------------------------------------------------------


def kill_process_tree(pid: int) -> bool:
    """Kill one process and its descendants. Returns True when a kill was sent."""
    try:
        pid = int(pid or 0)
    except (TypeError, ValueError):
        return False
    if pid <= 1 or pid == os.getpid():
        return False
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
            return True
        except (OSError, subprocess.SubprocessError):
            return False
    try:
        pgid = os.getpgid(pid)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    if pgid <= 1 or pgid == os.getpgrp():
        return False
    try:
        os.killpg(pgid, signal.SIGKILL)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


def kill_process_group(proc: "asyncio.subprocess.Process") -> None:
    """Kill the entire process tree to avoid orphaned children holding pipes.

    Why: proc.kill() only kills the direct child (shell). Grandchild processes
    (e.g. PM2 daemon) inherit stdout/stderr pipe fds. communicate() waits for
    pipe EOF, so if grandchildren still hold the pipe, the gather(waiter) hangs
    forever. How: POSIX kills the session created by start_new_session, Windows
    uses taskkill /T. Purpose: one call covers both platforms.
    """
    pid = getattr(proc, "pid", 0) or 0
    if pid == os.getpid() or kill_process_tree(pid):
        return
    with contextlib.suppress(Exception):
        proc.kill()


def _output_encodings() -> tuple[str, ...]:
    encodings = ["utf-8"]
    candidates = []
    try:
        candidates.append(locale.getpreferredencoding(False))
    except Exception:
        pass
    if sys.stdout is not None:
        candidates.append(getattr(sys.stdout, "encoding", "") or "")
    if os.name == "nt":
        # Legacy code pages for non-Python children: cmd writes pipes in the
        # OEM (console) code page, many native tools use the ANSI one. On
        # Chinese Windows both are cp936.
        candidates.extend(("oem", "mbcs"))
    seen = {"utf8"}
    for enc in candidates:
        key = str(enc or "").strip().lower().replace("-", "").replace("_", "")
        if not key or key in seen:
            continue
        seen.add(key)
        encodings.append(str(enc))
    return tuple(encodings)


def decode_process_output(data: bytes) -> str:
    """Decode child output: UTF-8 first, then the host's legacy code page.

    Why: a Windows console emits the OEM/ANSI code page (for example cp936)
    while a UTF-8 toolchain emits UTF-8; decoding everything as UTF-8 turned
    Chinese Windows output into replacement characters. How: try each candidate
    encoding in order and keep the first that decodes cleanly. Purpose: readable
    output on both platforms without changing what children emit.
    """
    if not data:
        return ""
    for enc in _output_encodings():
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


async def _read_stream_bounded(
    stream: asyncio.StreamReader | None,
    max_bytes: int,
) -> tuple[bytes, bool]:
    """Read stream until EOF while retaining at most max_bytes in memory.

    Continues draining after reaching max_bytes so the child process never
    deadlocks on a full OS pipe buffer.
    """
    if stream is None:
        return b"", False
    chunks: list[bytes] = []
    retained = 0
    truncated = False
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        if not truncated:
            remaining = max_bytes - retained
            if len(chunk) <= remaining:
                chunks.append(chunk)
                retained += len(chunk)
            else:
                if remaining > 0:
                    chunks.append(chunk[:remaining])
                    retained += remaining
                truncated = True
    return b"".join(chunks), truncated


async def _feed_stdin(
    stdin: asyncio.StreamWriter | None,
    input_bytes: bytes | None,
) -> None:
    if stdin is None:
        return
    try:
        if input_bytes:
            stdin.write(input_bytes)
            await stdin.drain()
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass
    finally:
        with contextlib.suppress(Exception):
            stdin.close()
        with contextlib.suppress(Exception):
            await stdin.wait_closed()


async def communicate_bounded(
    proc: asyncio.subprocess.Process,
    *,
    input_bytes: bytes | None = None,
    max_stdout_bytes: int = 2 * 1024 * 1024,
    max_stderr_bytes: int = 512 * 1024,
) -> tuple[bytes, bytes, bool, bool]:
    """Bounded replacement for proc.communicate().

    Returns (stdout_bytes, stderr_bytes, stdout_truncated, stderr_truncated).
    """
    _, (out_b, out_trunc), (err_b, err_trunc) = await asyncio.gather(
        _feed_stdin(proc.stdin, input_bytes),
        _read_stream_bounded(proc.stdout, max_stdout_bytes),
        _read_stream_bounded(proc.stderr, max_stderr_bytes),
    )
    await proc.wait()
    return out_b, err_b, out_trunc, err_trunc


async def cleanup_subprocess(
    proc: asyncio.subprocess.Process | None,
    waiter: asyncio.Task[Any] | None = None,
    *,
    wait_timeout: float = 5.0,
) -> None:
    """Kill subprocess group, bound pipe/task reaping, and close parent pipes."""
    if proc is None:
        return
    kill_process_group(proc)
    try:
        if waiter is not None:
            if not waiter.done():
                try:
                    await asyncio.wait_for(asyncio.shield(waiter), timeout=wait_timeout)
                except (asyncio.TimeoutError, Exception):
                    waiter.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await asyncio.wait_for(waiter, timeout=0.5)
            else:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    waiter.result()
        if proc.returncode is None:
            with contextlib.suppress(asyncio.TimeoutError, Exception):
                await asyncio.wait_for(proc.wait(), timeout=1.0)
    finally:
        transport = getattr(proc, "_transport", None)
        if transport is not None:
            with contextlib.suppress(Exception):
                transport.close()


# ---------------------------------------------------------------------------
#  Constants
# ---------------------------------------------------------------------------

_SENSITIVE_ENV_KEYS_UPPER = {
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
}


# ---------------------------------------------------------------------------
#  Environment
# ---------------------------------------------------------------------------

def safe_subprocess_env() -> dict[str, str]:
    """Return a subprocess env with common secret variables stripped.

    This is not a complete security boundary, but it meaningfully reduces
    accidental leakage from command execution.
    """
    env = os.environ.copy()
    # Python children of another interpreter would otherwise write their JSON
    # output in the host code page (for example cp936) instead of UTF-8.
    env.setdefault("PYTHONUTF8", "1")
    for k in list(env.keys()):
        ku = k.upper()
        if ku in _SENSITIVE_ENV_KEYS_UPPER:
            env.pop(k, None)
            continue
        if ku.endswith("_API_KEY"):
            env.pop(k, None)
            continue
    return env


# ---------------------------------------------------------------------------
#  Path resolution
# ---------------------------------------------------------------------------

def resolve_under_root(root: Path, rel_path: str) -> Path:
    """Resolve *rel_path* under *root*, raising if it escapes."""
    p = (root / rel_path).resolve()
    try:
        p.relative_to(root)
    except ValueError:
        raise ValueError("path escapes workspace root")
    return p


def _load_allowed_extra_roots(workspace_root: Path) -> list[Path]:
    """Load extra_roots from policy.yaml for defense in depth path checks."""
    data = load_policy_config(workspace_root)
    return parse_extra_roots(
        workspace_root,
        data.get("extra_roots") if isinstance(data, dict) else None,
    )


def resolve_and_classify(
    workspace_root: Path,
    path_str: str,
    *,
    workspace: Path | None = None,
) -> tuple[Path, str]:
    """Resolve path and classify trust level.

    Returns (resolved_path, trust_level).
    trust_level: 'workspace' | 'trusted' | 'external'
    Raises ValueError for invalid or escaping relative paths.
    """
    extra_roots = _load_allowed_extra_roots(workspace_root)
    resolved, display, trust_level = classify_path(
        workspace_root, extra_roots, path_str, workspace=workspace,
    )
    if resolved is None:
        raise ValueError(display)
    return resolved, trust_level


def resolve_under_allowed_roots(
    workspace_root: Path,
    path_str: str,
    *,
    workspace: Path | None = None,
) -> Path:
    """Resolve path under workspace, workspace_root, or policy-configured extra_roots.

    Allows untrusted external absolute paths (policy layer enforces approval).
    """
    resolved, _trust_level = resolve_and_classify(
        workspace_root, path_str, workspace=workspace,
    )
    return resolved


# ---------------------------------------------------------------------------
#  Policy / approval guard
# ---------------------------------------------------------------------------

async def request_guard(
    ctx: ToolContext,
    op: str,
    parameters: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Request supervisor policy decision and wait for approval when needed.

    Returns (op_response, error_result).
    error_result is None when the operation may proceed.
    """
    # [2026-09-06] Why: registry.authorize() pre-flights a tool's internal
    # guard (e.g. execute_command's command-level approval) before the adaptive
    # scheduler starts its async-upgrade timer; without a hand-off the tool
    # would request the same approval a second time. How: every approved guard
    # records an (op, canonical params) fingerprint on the ctx, and a matching
    # later request returns immediately. ctx objects are per tool call (the
    # scheduler snapshots before pre-flight), so fingerprints cannot leak
    # across calls. Purpose: one approval per exact guarded operation, with the
    # wait happening outside any execution timer.
    if _guard_fingerprint(op, parameters) in (getattr(ctx, "_approved_guard_fps", None) or ()):
        return {}, None
    op_res = await ctx.request_op(op, parameters)
    safety_level = str(op_res.get("safety_level") or "")

    if await ctx.check_cancelled():
        return op_res, {"ok": False, "error": "task cancelled", "cancelled": True}

    if safety_level == "deny":
        return op_res, {"ok": False, "error": op_res.get("reason", "denied")}

    if safety_level == "approval_required":
        approval_id = op_res.get("approval_id")
        approval = await ctx.wait_for_approval(approval_id)
        approval_status = str(approval.get("status") or "") if isinstance(approval, dict) else ""
        if approval_status == "cancelled":
            return op_res, {"ok": False, "error": "task cancelled", "approval_id": approval_id, "cancelled": True}
        if approval_status in APPROVAL_FAILURE_STATUSES:
            # [Audit A 2026-10] Why: every non-``allowed`` status used to be
            # reported as "user denied approval", so a Supervisor outage or a lost
            # approval was blamed on the human. How: pass the structured failure
            # through with denied=False. Purpose: the caller states what actually
            # failed and the guarded operation is still not executed.
            return op_res, {
                "ok": False,
                "error": str(approval.get("error") or f"approval {approval_status}"),
                "approval_id": approval_id,
                "approval_status": approval_status,
                "denied": False,
            }
        if approval_status != "allowed":
            return op_res, {
                "ok": False,
                "error": "user denied approval",
                "approval_id": approval_id,
                "denied": True,
            }

    if await ctx.check_cancelled():
        return op_res, {"ok": False, "error": "task cancelled", "cancelled": True}

    try:
        approved = getattr(ctx, "_approved_guard_fps", None)
        if not isinstance(approved, set):
            approved = set()
            setattr(ctx, "_approved_guard_fps", approved)
        approved.add(_guard_fingerprint(op, parameters))
    except Exception:
        pass

    return op_res, None


def _guard_fingerprint(op: str, parameters: dict[str, Any]) -> str:
    """Stable identity of one guarded operation for pre-approval hand-off."""
    try:
        canonical = json.dumps(parameters, sort_keys=True, default=str)
    except Exception:
        canonical = repr(sorted((parameters or {}).items()))
    return f"{op}:{canonical}"


async def guard_external_read(
    ctx: ToolContext,
    is_external: bool,
    rel_path: str,
    tool_name: str,
    reason: str = "",
    *,
    trust_level: str = "",
) -> dict[str, Any] | None:
    """Request approval for non-workspace paths. Returns error dict or None (proceed).

    If trust_level is provided, uses it directly. Otherwise falls back to is_external bool.
    """
    # workspace-level paths are fully trusted, skip approval
    if trust_level == "workspace":
        return None
    if trust_level and trust_level != "external":
        # trusted-level: still allow but could be gated by policy in the future
        if not is_external:
            return None
    if not is_external:
        return None
    _op, err = await request_guard(
        ctx, "read_file",
        {"path": rel_path, "tool_name": tool_name,
         "reason": reason or f"{tool_name} on external path: {rel_path}"},
    )
    if err is not None:
        return {
            "success": False,
            "cancelled": err.get("cancelled", False),
            "error": err.get("error", "denied"),
        }
    return None
