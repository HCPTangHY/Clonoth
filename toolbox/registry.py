from __future__ import annotations

import ast
import asyncio
from copy import deepcopy
import json
import logging
import sys
from pathlib import Path
from typing import Any, Awaitable, Callable, NamedTuple

from clonoth_runtime import get_float, load_runtime_config

from . import builtins as _builtins
from . import shells as _shells
from ._common import kill_process_group as _kill_process_group
from ._common import safe_subprocess_env as _safe_subprocess_env


ToolFunc = Callable[[dict[str, Any], Any], Awaitable[dict[str, Any]]]


class _ToolApproval(NamedTuple):
    registry: Any
    name: str
    func: ToolFunc
    spec: dict[str, Any]
    identity: str
    call_id: str
    complete: bool = False


def _approval_identity(spec: dict[str, Any], arguments: dict[str, Any]) -> str:
    # JSON identity, not Python equality: 1, 1.0 and True must remain distinct.
    # Do not stringify unsupported values or admit NaN/Infinity into an approval.
    if callable(spec.get("action_resolver")):
        resolver = spec["action_resolver"]
        spec = {
            **spec,
            "action_resolver": f"{resolver.__module__}:{resolver.__qualname__}@{id(resolver)}",
        }
    return json.dumps([spec, arguments], sort_keys=True, separators=(",", ":"), allow_nan=False)


def _json_text(value: Any) -> str:
    # [AutoC 2026-05-31] Why: registry-level fallback wrapping needs a stable
    # readable transcript for arbitrary legacy tool payloads. How: serialize JSON
    # values compactly and fall back to str() if serialization fails. Purpose: let
    # every tool result expose data.result even when the tool itself is old.
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        return str(value)


def _error_tool_response(message: Any, **fields: Any) -> dict[str, Any]:
    # [AutoC 2026-05-31] Why: registry-generated failures, such as missing tools or
    # script timeouts, bypass individual tool code. How: put the error in both error
    # and data.result, with optional metadata under data and top level. Purpose:
    # keep all registry-originated failures in the unified ok/data/error shape.
    text = str(message)
    data: dict[str, Any] = {"result": f"ERROR: {text}"}
    data.update(fields)
    response: dict[str, Any] = {"ok": False, "error": text, "data": data}
    response.update(fields)
    return response


def _ensure_tool_response_shape(result: Any) -> dict[str, Any]:
    # [AutoC 2026-05-31] Why: user-created external tools and older built-ins may
    # still return legacy top-level fields. How: preserve already unified payloads,
    # add data.result to ok=false payloads, and otherwise move legacy fields under
    # data while mirroring attachments during migration. Purpose: enforce the new
    # ok/data/error contract at the registry boundary without losing metadata.
    if not isinstance(result, dict):
        return {"ok": True, "data": {"result": str(result), "value": result}}

    data = result.get("data") if isinstance(result.get("data"), dict) else None
    if isinstance(data, dict) and isinstance(data.get("result"), str) and "ok" in result:
        # [AutoC 2026-05-31] Why: some already-migrated tools may still provide
        # attachments only at the top level for migration compatibility. How: add
        # the nested data.attachments mirror when it is missing. Purpose: keep the
        # attachment contract consistent at the registry boundary.
        attachments = result.get("attachments")
        if isinstance(attachments, list) and not isinstance(data.get("attachments"), list):
            result = dict(result)
            data = dict(data)
            data["attachments"] = attachments
            result["data"] = data
        return result

    ok_value = False if result.get("ok") is False else True
    error_value = result.get("error")
    if ok_value is False:
        merged_data = dict(data or {})
        if not isinstance(merged_data.get("result"), str):
            merged_data["result"] = f"ERROR: {error_value or 'unknown'}"
        for key, value in result.items():
            if key not in {"ok", "data", "error"} and key not in merged_data:
                merged_data[key] = value
        return {"ok": False, "data": merged_data, "error": str(error_value or merged_data.get("result") or "unknown")}

    merged_data = dict(data or {})
    for key, value in result.items():
        if key in {"ok", "data", "error"}:
            continue
        merged_data.setdefault(key, value)
    if not isinstance(merged_data.get("result"), str):
        for key in ("text", "description", "message", "output", "result", "note"):
            value = result.get(key)
            if isinstance(value, str):
                merged_data["result"] = value
                break
    if not isinstance(merged_data.get("result"), str):
        merged_data["result"] = _json_text({k: v for k, v in result.items() if k not in {"ok", "data", "error"}})

    response = {"ok": True, "data": merged_data}
    attachments = merged_data.get("attachments") or result.get("attachments")
    if isinstance(attachments, list):
        response["attachments"] = attachments
        merged_data.setdefault("attachments", attachments)
    return response


def _approval_failure_response(err: dict[str, Any]) -> dict[str, Any]:
    """Shape a ``request_guard`` failure for the scheduler and engine.

    [Audit A 2026-10] Why: authorize() forwarded only ok/error/cancelled, so an
    approval_unavailable / approval_lost / approval_error (Supervisor outage or a
    vanished approval) was indistinguishable downstream from a human denial.
    How: mirror the structured approval fields and keep ``denied`` False unless
    request_guard actually saw a denial. Purpose: the tool channel reports what
    happened and never blames the user for an infrastructure failure.
    """
    status = err.get("approval_status")
    result: dict[str, Any] = {
        "ok": False,
        "error": err.get("error", "denied"),
        "cancelled": err.get("cancelled", False),
        "approval_id": err.get("approval_id"),
        "denied": bool(err.get("denied", False)),
    }
    if isinstance(status, str) and status:
        result["approval_status"] = status
    return result


def _extract_tool_spec(py: Path) -> tuple[dict[str, Any] | None, float | None]:
    """Extract tool spec from a python file via AST.

    External tool format:
        SPEC = { ... }
        TIMEOUT_SEC = 60  # optional

        if __name__ == "__main__":
            # reads JSON from stdin, writes JSON to stdout

    Security:
    - We do NOT import or execute the module at registration time.
    - We only parse literals via ast.literal_eval.
    - At invocation, the script runs as an isolated subprocess.
    """

    try:
        text = py.read_text(encoding="utf-8")
    except Exception:
        return None, None

    try:
        tree = ast.parse(text, filename=str(py))
    except SyntaxError:
        return None, None

    vals: dict[str, Any] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for tgt in node.targets:
            if not isinstance(tgt, ast.Name):
                continue
            name = tgt.id
            if name not in {"SPEC", "TIMEOUT_SEC"}:
                continue
            try:
                vals[name] = ast.literal_eval(node.value)
            except Exception:
                continue

    spec = vals.get("SPEC")
    if not isinstance(spec, dict):
        return None, None

    timeout_sec: float | None = None
    if isinstance(vals.get("TIMEOUT_SEC"), (int, float)):
        timeout_sec = float(vals.get("TIMEOUT_SEC"))

    return spec, timeout_sec


def _make_script_tool(*, script_path: Path, timeout_sec: float | None) -> ToolFunc:
    """Create a tool function that runs a Python script as a subprocess.

    Protocol:
    - Input: tool arguments as JSON on stdin
    - Output: result as JSON on stdout
    - Environment: sensitive variables stripped
    - Timeout: configurable
    """

    async def _run(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
        root = getattr(ctx, "workspace_root", None)
        default_timeout_sec = 60.0
        if isinstance(root, Path):
            try:
                runtime_cfg = load_runtime_config(root)
                default_timeout_sec = get_float(
                    runtime_cfg,
                    "tools.script.default_timeout_sec",
                    60.0,
                    min_value=1.0,
                    max_value=3600.0,
                )
            except Exception:
                default_timeout_sec = 60.0

        timeout_val = float(timeout_sec) if timeout_sec is not None else float(default_timeout_sec)
        max_output = 16000
        max_script_stdout_bytes = 2 * 1024 * 1024
        max_script_stderr_bytes = 512 * 1024

        input_json = json.dumps(args or {}, ensure_ascii=False)

        from ._common import cleanup_subprocess, communicate_bounded

        proc: asyncio.subprocess.Process | None = None
        waiter: asyncio.Task[Any] | None = None
        try:
            sub_env = _safe_subprocess_env()
            # Runtime identity overrides inherited values from a parent tool process.
            context_env = {
                "CLONOTH_WORKSPACE": str(root) if isinstance(root, Path) else "",
                "CLONOTH_SESSION_ID": str(getattr(ctx, "session_id", "") or ""),
                "CLONOTH_TASK_ID": str(getattr(ctx, "task_id", "") or ""),
                "CLONOTH_SUPERVISOR_URL": str(getattr(ctx, "supervisor_url", "") or ""),
            }
            for key, value in context_env.items():
                if value:
                    sub_env[key] = value
                else:
                    sub_env.pop(key, None)
            proc = await asyncio.create_subprocess_exec(
                sys.executable, *(['-B', '-X', 'utf8'] if sys.platform == 'win32' else []), str(script_path),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(root) if isinstance(root, Path) else None,
                env=sub_env,
                start_new_session=sys.platform != 'win32',
            )
            waiter = asyncio.create_task(
                communicate_bounded(
                    proc,
                    input_bytes=input_json.encode("utf-8"),
                    max_stdout_bytes=max_script_stdout_bytes,
                    max_stderr_bytes=max_script_stderr_bytes,
                )
            )
            started = asyncio.get_running_loop().time()
            while True:
                done, _pending = await asyncio.wait({waiter}, timeout=0.2)
                if waiter in done:
                    stdout_bytes, stderr_bytes, out_trunc, _err_trunc = waiter.result()
                    break
                try:
                    if hasattr(ctx, "check_cancelled") and await ctx.check_cancelled():
                        await cleanup_subprocess(proc, waiter, wait_timeout=5.0)
                        return _error_tool_response("script task cancelled", cancelled=True)
                except Exception:
                    pass
                if asyncio.get_running_loop().time() - started >= timeout_val:
                    await cleanup_subprocess(proc, waiter, wait_timeout=5.0)
                    return _error_tool_response(f"script timeout after {timeout_val}s")
        except asyncio.CancelledError:
            await cleanup_subprocess(proc, waiter, wait_timeout=1.5)
            raise
        except asyncio.TimeoutError:
            await cleanup_subprocess(proc, waiter, wait_timeout=5.0)
            return _error_tool_response(f"script timeout after {timeout_val}s")
        except Exception as e:
            await cleanup_subprocess(proc, waiter, wait_timeout=1.5)
            return _error_tool_response(f"script execution failed: {e}")

        stdout_text = stdout_bytes.decode("utf-8", errors="replace").strip()
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()

        if proc.returncode != 0:
            # [AutoC 2026-05-31] Why: migrated external tools may intentionally
            # exit non-zero after printing a structured ok=false JSON payload.
            # How: parse stdout first and preserve the tool-owned error fields,
            # adding data.result only when the payload does not already have it.
            # Purpose: keep failures readable without discarding specific messages.
            try:
                parsed = json.loads(stdout_text)
                if isinstance(parsed, dict) and parsed.get("ok") is False:
                    parsed_data = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
                    if not isinstance(parsed_data.get("result"), str):
                        parsed = dict(parsed)
                        parsed_data = dict(parsed_data)
                        parsed_data["result"] = f"ERROR: {parsed.get('error', f'script exited with code {proc.returncode}')}"
                        parsed["data"] = parsed_data
                    return parsed
            except (json.JSONDecodeError, ValueError):
                pass
            return _error_tool_response(
                f"script exited with code {proc.returncode}",
                stderr=stderr_text[:2000] if stderr_text else "",
                stdout=stdout_text[:2000] if stdout_text else "",
            )

        if out_trunc and stdout_text.lstrip().startswith(("{", "[")):
            return _error_tool_response(
                "script stdout exceeded 2MiB limit; write large payloads to a file instead",
                stdout=stdout_text[:2000],
            )

        # Decode JSON before truncating: structured results are bounded downstream.
        try:
            result = json.loads(stdout_text)
            if isinstance(result, dict):
                return _ensure_tool_response_shape(result)
            return {"ok": True, "data": {"result": str(result)[:max_output], "value": result}}
        except json.JSONDecodeError:
            stdout_text = stdout_text[:max_output]
            if out_trunc:
                stdout_text += "\n...<truncated>"
            return {"ok": True, "data": {"result": stdout_text, "output": stdout_text}}

    return _run


class ToolRegistry:
    def __init__(self, *, workspace_root: Path, tools_dir: Path) -> None:
        self.workspace_root = workspace_root
        self.tools_dir = tools_dir

        self._tool_specs: dict[str, dict[str, Any]] = {}
        self._tool_funcs: dict[str, ToolFunc] = {}

        self._load_builtin_meta_tools()
        self._builtin_specs = dict(self._tool_specs)
        self._builtin_funcs = dict(self._tool_funcs)

        self.reload()

    def register_builtin_tool(
        self,
        name: str,
        description: str,
        input_schema: dict[str, Any],
        func: ToolFunc,
        *,
        pure: bool = False,
        action_field: str | None = None,
        action_resolver: Callable[[dict[str, Any]], str | None] | None = None,
        default_action: str | None = None,
    ) -> Callable[[], None]:
        """Register one builtin tool declared by a built-in plugin.

        Why: some built-in tools now live with their owning plugin instead of
        the central registry table. How: install the spec and callable into the
        active maps and, when available, into the builtin snapshots used by
        reload(). Purpose: plugin-owned builtin tools remain visible after tools
        hot-reload and cannot be overridden by external script tools.

        Returns a disposer that removes only this exact registration: the
        identity check on func prevents an earlier disposer from removing a
        later same-name replacement. Disposal also drops the builtin snapshots
        so a later reload() cannot resurrect the removed tool.
        """
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("builtin tool name is required")
        if not isinstance(input_schema, dict):
            input_schema = {"type": "object", "properties": {}, "required": []}
        if not callable(func):
            raise TypeError(f"builtin tool function is not callable: {clean_name}")

        spec: dict[str, Any] = {
            "name": clean_name,
            "description": str(description or ""),
            "input_schema": input_schema,
            "pure": bool(pure),
        }
        if isinstance(action_field, str) and action_field.strip():
            spec["action_field"] = action_field.strip()
        if callable(action_resolver):
            spec["action_resolver"] = action_resolver
        if isinstance(default_action, str) and default_action.strip():
            spec["default_action"] = default_action.strip()
        self._tool_specs[clean_name] = spec
        self._tool_funcs[clean_name] = func

        # Why: plugin tools are registered after ToolRegistry.__init__ has already
        # captured its builtin snapshot. How: refresh the snapshots when they
        # exist. Purpose: later reload() calls keep plugin-declared tools.
        if hasattr(self, "_builtin_specs"):
            self._builtin_specs[clean_name] = spec
        if hasattr(self, "_builtin_funcs"):
            self._builtin_funcs[clean_name] = func

        def _dispose() -> None:
            self._remove_builtin_tool(clean_name, func)

        # Why: tool disposers must join the same per-plugin ledger as hooks so
        # unload_plugin() undoes every surface a plugin touched. How: when a
        # ledger is attached (via Contributions.mount) and a loader collecting
        # block is active, record here. Purpose: delete the loader's manual
        # bridging of tool disposers.
        ledger = getattr(self, "_disposal_ledger", None)
        if ledger is not None:
            ledger.record(_dispose, key=("tool", self, clean_name))
        return _dispose

    def set_disposal_ledger(self, ledger: Any) -> None:
        """Attach the shared disposal ledger (see engine/registry_core.py)."""
        self._disposal_ledger = ledger

    def _remove_builtin_tool(self, name: str, func: ToolFunc) -> bool:
        """Remove one builtin tool only when it is still the registered callable."""
        if self._tool_funcs.get(name) is not func:
            return False
        self._tool_specs.pop(name, None)
        self._tool_funcs.pop(name, None)
        if hasattr(self, "_builtin_specs"):
            self._builtin_specs.pop(name, None)
        if hasattr(self, "_builtin_funcs"):
            self._builtin_funcs.pop(name, None)
        return True

    def _load_builtin_meta_tools(self) -> None:
        builtins: list[tuple[str, str, dict[str, Any], ToolFunc]] = [
            (
                "list_dir",
                "List one or more directories under workspace root. Supports batch listing and recursive mode. Ignores .git by default.",
                {
                    "type": "object",
                    "properties": {
                        "paths": {
                            "type": "array",
                            "description": "Array of directory paths to list (relative to workspace root). MUST be an array even for single directory.",
                            "items": {"type": "string"},
                        },
                        "recursive": {
                            "type": "boolean",
                            "description": "Whether to list subdirectories recursively. Default false.",
                        },
                        "path": {"type": "string", "description": "(Legacy) Single directory path."},
                    },
                    "required": [],
                },
                _builtins.list_dir,
            ),
            (
                "read_file",
                "Read one or more files under workspace root. Supports text files (up to 500 lines / 64 KB per read; >10 MB files default to a 50-line head preview, with bounded streaming for explicit ranges), images (multimodal), and binary files. Policy+approval guarded.",
                {
                    "type": "object",
                    "properties": {
                        "files": {
                            "type": "array",
                            "description": "Preferred: array of file objects. Each has: path (required), startLine (optional, 1-based), endLine (optional, 1-based inclusive).",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "path": {"type": "string", "description": "File path relative to workspace root."},
                                    "startLine": {"type": "integer", "description": "Start line (1-based, inclusive). Text only; supports bounded streaming on files larger than 10 MB."},
                                    "endLine": {"type": "integer", "description": "End line (1-based, inclusive). Only for text files."},
                                },
                                "required": ["path"],
                            },
                        },
                        "path": {"type": "string", "description": "Single-file shorthand; prefer the files array."},
                        "start_line": {"type": "integer", "description": "Start line for single-file shorthand."},
                        "end_line": {"type": "integer", "description": "End line for single-file shorthand."},
                    },
                    "required": [],
                },
                _builtins.read_file,
            ),
            (
                "write_file",
                "Write a text file under workspace root (policy+approval guarded).",
                {
                    "type": "object",
                    "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                    "required": ["path", "content"],
                },
                _builtins.write_file,
            ),
            (
                "apply_diff",
                "Apply sequential search/replace diffs to a file. "
                "Each diff specifies an exact 'search' string and a 'replace' string. "
                "The search must match 100% exactly (including whitespace and indentation). "
                "Multiple diffs are applied in order; each operates on the result of the previous. "
                "If 'start_line' is omitted and search matches multiple locations, the diff is rejected. "
                "Policy+approval guarded.",
                {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "File path relative to workspace root.",
                        },
                        "diffs": {
                            "type": "array",
                            "description": "Array of diff objects to apply sequentially.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "search": {
                                        "type": "string",
                                        "description": "Exact text to find. Must match 100% including whitespace and indentation.",
                                    },
                                    "replace": {
                                        "type": "string",
                                        "description": "Replacement text.",
                                    },
                                    "start_line": {
                                        "type": "integer",
                                        "description": "(Recommended) 1-based line number from the original file to start searching from. Required when search matches multiple locations. Line shifts from earlier diffs are compensated automatically.",
                                    },
                                },
                                "required": ["search", "replace"],
                            },
                        },
                    },
                    "required": ["path", "diffs"],
                },
                _builtins.apply_diff,
            ),
            (
                "execute_command",
                "Execute a shell command in workspace root (policy+approval guarded; secrets are stripped from env; default timeout 90s; long-running commands may upgrade to background execution). Write the command in the syntax of the selected shell.",
                _shells.extend_schema({
                    "type": "object",
                    "properties": {
                        "command": {"type": "string"},
                        "timeout_sec": {"type": "number", "description": "Timeout in seconds (default 90s)."},
                    },
                    "required": ["command"],
                }),
                _builtins.execute_command,
            ),
            (
                "set_workspace",
                "Switch to a named workspace. Changes cwd for execute_command and path resolution for file tools. Also isolates memory storage. Workspace names are abstract labels; a filesystem path binding is optional.",
                {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Workspace name (e.g. 'tangqiu', 'clonoth', '闲聊'). Auto-registered if new."},
                        "path": {"type": "string", "description": "Optional: absolute or workspace-relative directory path to bind. Updates the cwd."},
                    },
                    "required": ["name"],
                },
                _builtins.set_workspace,
            ),
            (
                "grep",
                "Search file contents using pattern matching (like grep). Supports regex, glob filter, replace mode, and output_mode (content/files_only/count). Search is case-insensitive; replace is case-sensitive.",
                {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "path": {"type": "string", "description": "Directory or file path to search in (relative or absolute). Supports single file. Default '.'"},
                        "mode": {"type": "string", "description": "search (default, case-insensitive) or replace (case-sensitive)", "enum": ["search", "replace"]},
                        "pattern": {"type": "string", "description": "file glob pattern, e.g. '*.py', '**/*.js'. Default '**/*'"},
                        "isRegex": {"type": "boolean", "description": "treat query as regex. Default false"},
                        "maxResults": {"type": "integer", "description": "max matches for search mode. Default 100"},
                        "replace": {"type": "string", "description": "Replacement string for replace mode. Supports $1/$2 and backslash-number capture groups when isRegex=true; otherwise literal."},
                        "maxFiles": {"type": "integer", "description": "max files to modify in replace mode. Default 50"},
                        "output_mode": {"type": "string", "description": "Output format: content (default, full match text), files_only (file paths only), count (match count per file)", "enum": ["content", "files_only", "count"]},
                    },
                    "required": ["query"],
                },
                _builtins.search_in_files,
            ),
            (
                "manage_tool",
                "Manage external tools under tools/: action='upsert' creates or updates a Python script "
                "(JSON in via stdin, JSON out via stdout) and reloads the registry; action='reload' reloads tools/.",
                {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["upsert", "reload"], "description": "Operation. Defaults to upsert when name/script is given, otherwise reload."},
                        "name": {"type": "string"},
                        "description": {"type": "string"},
                        "input_schema": {"type": "object"},
                        "script": {"type": "string", "description": "Python script body. Has access to: args (dict from stdin), output(result), fail(error)."},
                        "timeout_sec": {"type": "number"},
                        "pure": {"type": "boolean", "description": "[upsert] Pure/side-effect-free tool; safe for parallel execution. Default false."},
                        "async_mode": {"type": "boolean", "description": "[upsert] Execute in background and deliver results via preempt. Default false."},
                    },
                    "required": ["action"],
                },
                _builtins.manage_tool,
            ),
            (
                "request_restart",
                "Request supervisor to restart engine/all (policy+approval guarded; creates a git checkpoint of tracked files and includes git diff summary).",
                {
                    "type": "object",
                    "properties": {
                        "target": {"type": "string", "enum": ["engine", "all"]},
                        "reason": {"type": "string"},
                    },
                    "required": ["target"],
                },
                _builtins.request_restart,
            ),
            (
                "manage_schedule",
                "Manage data/schedules.yaml: action='list' lists schedules; action='upsert' creates or patches "
                "a message/script schedule; action='delete' removes one. Changes require approval.",
                {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["list", "upsert", "delete"], "description": "Operation: list (default), upsert, or delete."},
                        "id": {"type": "string", "description": "[upsert/delete] Unique schedule id."},
                        "cron": {"type": "string", "description": "5-field cron: minute hour day month weekday (UTC)"},
                        "text": {"type": "string", "description": "message text injected as inbound (for message type); prefix text (for script type)"},
                        "type": {"type": "string", "enum": ["message", "script"], "description": "schedule type: message (default) or script"},
                        "command": {"type": "string", "description": "shell command to run (required for script type). stdout must be a single-line JSON object with a 'text' field: {\"text\": \"message to inject\"}. Optional 'attachments' field for file paths. Empty stdout = silent skip (if silent=true) or prefix-only injection."},
                        "timeout": {"type": "integer", "description": "script timeout in seconds (default 30, script type only)"},
                        "silent": {"type": "boolean", "description": "if true, skip inbound when script stdout is empty (default true, script type only)"},
                        "conversation_key": {"type": "string", "description": "Conversation key (defaults to current session's conversation_key, then scheduler:{id})."},
                        "entry_node_id": {"type": "string", "description": "optional entry node override for the injected inbound"},
                        "workflow_id": {"type": "string", "description": "optional workflow override"},
                        "enabled": {"type": "boolean"},
                        "once": {"type": "boolean", "description": "if true, auto-delete after first trigger"},
                    },
                    "required": ["action"],
                },
                _builtins.manage_schedule,
            ),
            (
                "get_context_window",
                "Get current context window token usage for this session. "
                "Returns actual LLM-reported tokens (if available), character-based estimates, "
                "compact threshold, and utilization ratio. "
                "Use this to check how much context budget remains before automatic compaction triggers.",
                {"type": "object", "properties": {}, "required": []},
                _builtins.get_context_window,
            ),
        ]

        pure_builtins = {"list_dir", "read_file", "get_context_window"}
        action_declarations: dict[str, tuple[str, Callable[[dict[str, Any]], str | None]]] = {
            "grep": ("mode", _builtins.resolve_grep_action),
            "manage_tool": ("action", _builtins.resolve_manage_tool_action),
            "manage_schedule": ("action", _builtins.resolve_manage_schedule_action),
        }
        for name, desc, schema, func in builtins:
            # Why: built-in tools now have a public registration path shared by
            # registry-owned and plugin-owned tools. How: seed the central table
            # through register_builtin_tool(). Purpose: keep one code path for
            # validating and storing builtin specs.
            act_meta = action_declarations.get(name)
            self.register_builtin_tool(
                name,
                desc,
                schema,
                func,
                pure=(name in pure_builtins),
                action_field=act_meta[0] if act_meta else None,
                action_resolver=act_meta[1] if act_meta else None,
            )

        # [2026-09-06] Why: execute_command runs a second, internal guard
        # (op="execute_command", command-level approval) inside its body. The
        # adaptive async scheduler pre-flights only the registry-level guard,
        # so the internal approval wait still sat inside the timed execution
        # task and pending approvals were counted toward the 60s async-upgrade
        # threshold. How: declare the internal guard on the spec; authorize()
        # pre-flights it and request_guard hands off via ctx fingerprints.
        # Purpose: the upgrade timer measures only post-approval execution.
        # register_builtin_tool stores the same spec object in both the active
        # map and the builtin snapshot, so in-place mutation covers reload().
        _cmd_spec = self._tool_specs.get("execute_command")
        if isinstance(_cmd_spec, dict):
            _cmd_spec["guard_op"] = "execute_command"
            _cmd_spec["guard_params"] = ["command", "shell"]

    def reload(self) -> int:
        """Reload external tools under tools/.

        Returns total number of tools available.
        """

        self._tool_specs = dict(self._builtin_specs)
        self._tool_funcs = dict(self._builtin_funcs)

        self.tools_dir.mkdir(parents=True, exist_ok=True)
        (self.tools_dir / "__init__.py").touch(exist_ok=True)

        if str(self.workspace_root) not in sys.path:
            sys.path.insert(0, str(self.workspace_root))

        builtin_names = set(self._tool_specs.keys())

        for py in sorted(self.tools_dir.glob("*.py")):
            if py.name == "__init__.py":
                continue

            spec, timeout_sec = _extract_tool_spec(py)
            if spec is None:
                continue

            name = spec.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            name = name.strip()

            if name in builtin_names or name in _builtins.RESERVED_TOOL_NAMES:
                continue

            description = str(spec.get("description", ""))
            input_schema = spec.get("input_schema")
            if not isinstance(input_schema, dict):
                input_schema = {"type": "object", "properties": {}, "required": []}

            # [AutoC 2026-05-31] Why: external tools may declare SPEC.result_format
            # so result_to_raw() can route by an explicit formatter id before
            # falling back to structural predicates. How: copy the literal field
            # into the registered spec when it is a non-empty string. Purpose: keep
            # tool metadata available without changing any tool return payload.
            registered_spec = {
                "name": name,
                "description": description,
                "input_schema": input_schema,
                "async_mode": bool(spec.get("async_mode", False)),
                # 兼容旧脚本的错误标记。调试 API 可写入，图像生成会保存文件。
                "pure": spec.get("pure") is True and name not in {"clonoth_debug", "generate_nai_image"},
            }
            result_format = spec.get("result_format")
            if isinstance(result_format, str) and result_format.strip():
                registered_spec["result_format"] = result_format.strip()
            for opt_key in ("action_field", "default_action"):
                opt_val = spec.get(opt_key)
                if isinstance(opt_val, str) and opt_val.strip():
                    registered_spec[opt_key] = opt_val.strip()
            self._tool_specs[name] = registered_spec
            self._tool_funcs[name] = _make_script_tool(
                script_path=py.resolve(), timeout_sec=timeout_sec,
            )

        return len(self._tool_specs)

    def list_specs(self) -> list[dict[str, Any]]:
        return sorted(self._tool_specs.values(), key=lambda spec: spec["name"])

    def get_spec(self, name: str) -> dict[str, Any] | None:
        """按名称获取单个工具的 spec，不存在返回 None。"""
        return self._tool_specs.get(name)

    @staticmethod
    def _clear_tool_approval(ctx: Any) -> None:
        # request_guard fingerprints are also per invocation, not per context life.
        for attr in ("_registry_approval", "_approved_guard_fps"):
            if hasattr(ctx, attr):
                delattr(ctx, attr)

    def _check_tool_approval(self, *, name: str, arguments: dict[str, Any], ctx: Any) -> dict[str, Any] | None:
        """An approval belongs to one implementation, specification and argument set."""
        func = self._tool_funcs.get(name)
        grant = getattr(ctx, "_registry_approval", None)
        if func is None:
            reason = "tool unavailable after approval" if grant is not None else "tool not found"
            return _error_tool_response(f"{reason}: {name}", rejection_code="tool_unavailable", denied=False)
        try:
            identity = _approval_identity(self._tool_specs.get(name) or {}, arguments) if grant is not None else None
        except (TypeError, ValueError, RecursionError):
            identity = None  # Invalid JSON after approval is also a changed call.
        if grant is not None and (
            grant.registry is not self or grant.name != name or grant.func is not func
            or grant.identity != identity
            or grant.call_id != str(getattr(ctx, "tool_call_id", "") or "")
        ):
            return _error_tool_response(
                f"tool changed during approval; execution cancelled: {name}",
                rejection_code="tool_changed", denied=False,
            )
        return None

    async def authorize(self, *, name: str, arguments: dict[str, Any], ctx: Any) -> dict[str, Any] | None:
        """Run the policy + approval gate without executing the tool.

        [AutoC 2026-08-28] Why: the adaptive async scheduler must finish
        approval before its execution task — and its upgrade timer — start.
        Approval waiting used to happen inside the running task, so the
        threshold counted dialog time and long-pending approvals were
        mislabeled "auto-upgraded to async". How: extract the request_guard
        half of execute(); execute() delegates here unless the caller passes
        _authorized=True after a successful pre-flight. Purpose: denied
        commands never start, and the threshold measures only approved,
        actually-running execution time.

        Returns None when the call may proceed, else the error-shaped result.
        """
        complete = False
        try:
            func = self._tool_funcs.get(name)
            if func is None:
                return _error_tool_response(f"tool not found: {name}", rejection_code="tool_unavailable", denied=False)
            call_id = str(getattr(ctx, "tool_call_id", "") or "")
            grant = getattr(ctx, "_registry_approval", None)
            if grant is not None and grant.call_id != call_id:
                self._clear_tool_approval(ctx)
                grant = None
            if grant is not None:
                changed = self._check_tool_approval(name=name, arguments=arguments, ctx=ctx)
                if changed is not None:
                    return changed
                if grant.complete:
                    complete = True
                    return None
                return _error_tool_response(f"tool authorization incomplete: {name}", rejection_code="tool_not_authorized", denied=False)
            # Only this invocation may reuse the preflight via execute(). The
            # canonical JSON snapshot also catches in-place edits and type changes.
            spec = self._tool_specs.get(name) or {}
            try:
                identity = _approval_identity(spec, arguments)
            except (TypeError, ValueError, RecursionError):
                return _error_tool_response(
                    f"tool definition or arguments are not valid JSON: {name}",
                    rejection_code="tool_invalid_json", denied=False,
                )
            grant = _ToolApproval(self, name, func, deepcopy(spec), identity, call_id)
            ctx._registry_approval = grant
            ctx.tool_name = name
            from ._common import request_guard
            _op, _err = await request_guard(ctx, "tool_call", {"tool_name": name, "arguments": arguments})
            if _err is not None:
                return _approval_failure_response(_err)
            changed = self._check_tool_approval(name=name, arguments=arguments, ctx=ctx)
            if changed is not None:
                return changed
            # Preserve the preflight's declared internal guard, not a replacement.
            _spec = grant.spec
            _guard_op = str(_spec.get("guard_op") or "").strip()
            if _guard_op:
                _guard_params = {
                    k: arguments[k]
                    for k in (_spec.get("guard_params") or [])
                    if isinstance(k, str) and k in (arguments or {})
                }
                _op2, _err2 = await request_guard(ctx, _guard_op, _guard_params)
                if _err2 is not None:
                    return _approval_failure_response(_err2)
            changed = self._check_tool_approval(name=name, arguments=arguments, ctx=ctx)
            if changed is not None:
                return changed
            if getattr(ctx, "_registry_approval", None) is not grant:
                return _error_tool_response(f"tool authorization invalidated: {name}", rejection_code="tool_not_authorized", denied=False)
            ctx._registry_approval = grant._replace(complete=True)
            complete = True
            return None
        finally:
            if not complete:
                self._clear_tool_approval(ctx)

    async def execute(self, *, name: str, arguments: dict[str, Any], ctx: Any, _authorized: bool = False) -> dict[str, Any]:
        # [AutoC 2026-08-10] 统一工具级审批：所有真实工具调用先过 supervisor policy。
        # 伪工具（finish / intermediate_reply 等）不经过 registry，天然跳过。
        # 内部已有路径/命令级审批的工具（read_file / write_file / execute_command
        # 等）在 policy.yaml tools.rules 里配 auto，避免双重拦截；其余工具默认
        # approval_required，由前端/Discord 按 trust_level（空 = 无路径）+ 用户偏好
        # 自动批准或弹人工审批。_authorized=True 供调度器预授权后跳过二次审批。
        try:
            if not _authorized:
                denied = await self.authorize(name=name, arguments=arguments, ctx=ctx)
                if denied is not None:
                    return denied
            changed = self._check_tool_approval(name=name, arguments=arguments, ctx=ctx)
            if changed is not None:
                return changed
            grant = getattr(ctx, "_registry_approval", None)
            if grant is not None and not grant.complete:
                return _error_tool_response(f"tool authorization incomplete: {name}", rejection_code="tool_not_authorized", denied=False)
            # _authorized without a grant preserves the existing trusted internal
            # caller contract. Real scheduler paths always carry a checked grant.
            # No await between validation and invocation of the current callable.
            func = self._tool_funcs.get(name)
            return _ensure_tool_response_shape(await func(arguments, ctx))
        finally:
            self._clear_tool_approval(ctx)

    async def load_remote_tools(self, supervisor_url: str, http=None) -> int:
        """Load remote-worker tools from Supervisor and register wrappers."""
        # [AutoC 2026-08-01] Register Supervisor-brokered remote tools as first-class
        # ToolRegistry entries. Why: AI/tool tasks should call remote workers through
        # the same registry path as builtin, script, and MCP tools. How: fetch the
        # broker tool list, skip names that would override builtin or local script
        # tools, then install a small wrapper per remote tool. Purpose: remote tools
        # are available after startup and hot reload without changing inference code.
        return len(await self.refresh_remote_tools(supervisor_url, http))

    async def refresh_remote_tools(self, supervisor_url: str, http=None) -> set[str]:
        """Return only names confirmed by this fetch; keep unchanged callables stable during approvals."""
        from . import remote_runtime

        fresh: set[str] = set()
        try:
            tools = await remote_runtime.list_remote_tools(supervisor_url, http)
        except Exception:
            logging.warning("[registry] remote tool list unavailable, skipping")
            return fresh

        builtin_names = set(self._builtin_specs.keys())
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            registered_name = str(tool.get("name") or "").strip()
            previous = self._tool_specs.get(registered_name)
            if (not registered_name or registered_name in builtin_names
                    or (previous is not None and "remote" not in previous)):
                continue

            description = str(tool.get("description") or "").strip()
            schema = tool.get("input_schema")
            if not isinstance(schema, dict):
                schema = {"type": "object", "properties": {}, "required": []}
            try:
                timeout_sec = float(tool.get("timeout_sec") or 60.0)
            except Exception:
                timeout_sec = 60.0

            spec = {
                "name": registered_name,
                "description": description or registered_name,
                "input_schema": schema,
                "timeout_sec": timeout_sec,
                "remote": tool.get("remote") if isinstance(tool.get("remote"), dict) else {},
            }
            fresh.add(registered_name)
            if previous is None or _approval_identity(previous, {}) != _approval_identity(spec, {}):
                self._tool_specs[registered_name] = spec
                self._tool_funcs[registered_name] = _make_remote_tool(registered_name, timeout_sec, supervisor_url)
        return fresh

def _make_remote_tool(registered_name: str, timeout_sec: float, supervisor_url: str) -> ToolFunc:
    async def _call(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
        # [AutoC 2026-08-01] Defer remote runtime import until execution. Why: the
        # registry module is imported by many engine paths, but remote HTTP client
        # code is only needed for remote tools. How: import inside the wrapper and
        # pass the fixed registered name, timeout, and Supervisor URL. Purpose: keep
        # remote tool calls isolated while preserving the standard ToolFunc shape.
        from . import remote_runtime

        return await remote_runtime.call_remote_tool(ctx, registered_name, args or {}, timeout_sec, supervisor_url)
    return _call
