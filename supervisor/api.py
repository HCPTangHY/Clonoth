from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
import logging
import os
import secrets
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, File, HTTPException, Query, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, Response
from starlette.types import Scope

from . import notifications, web_access
from .config_store import ConfigStore
from .event_budget import MAX_EVENT_BYTES, websocket_text
from .process_manager import ProcessManager
from .remote_workers import (
    RemoteCallNotFound,
    RemoteToolNotFound,
    RemoteWorkerBusy,
    RemoteWorkerManager,
    RemoteWorkerUnavailable,
    send_worker_json as _send_worker_ws_json,
)
from .state import SupervisorState
from .types import (
    AdminStateOut,
    AppConfigPublic,
    Approval,
    ApprovalDecisionIn,
    ApprovalRequestIn,
    ApprovalStatus,
    ConfigReloadOut,
    Event,
    HandoffEventIn,
    HealthOut,
    InboundAckIn,
    InboundAckOut,
    InboundMessageIn,
    InboundMessageOut,
    InboundWorkItem,
    OpenAIConfigPublic,
    OpenAIConfigSecret,
    OpenAIConfigUpdateIn,
    ProviderUpdateIn,
    ActiveProviderIn,
    FallbacksUpdateIn,
    OpRequestIn,
    OpRequestOut,
    OutboundMessageIn,
    OutboundMessageOut,
    RestartIn,
    RestartOut,
    RemoteCallCancelIn,
    RemoteCallCancelOut,
    RemoteCallCreateIn,
    RemoteCallCreateOut,
    RemoteCallResultOut,
    RemoteToolsOut,
    RemoteWorkerInfo,
    Task,
    TaskCompleteIn,
    TaskKind,
    TaskStatus,
)
from .panel_auth import PanelAuth
from .admin_api import (
    create_admin_router,
    get_admin_token,
    get_web_auth,
    init_admin_token,
    init_web_auth,
    verify_admin_token,
    verify_machine_admin_token,
)
import hmac as _hmac
from engine.model import resolve_provider
from engine.node import load_node


logger = logging.getLogger(__name__)

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _provider_public_value(cfg: Any, key: str) -> str:
    if isinstance(cfg, dict):
        return str(cfg.get(key) or "")
    return str(getattr(cfg, key, "") or "")


def _resolve_session_active_node_effective(
    *,
    st: SupervisorState,
    cs: ConfigStore,
    session_id: str,
    base: dict[str, Any],
) -> dict[str, Any]:
    """Return active_node data with backend-authoritative provider resolution."""
    result = dict(base)
    node_id = str(result.get("node_id") or result.get("target_node_id") or "").strip()
    if not node_id:
        return result

    try:
        node = load_node(Path(st.workspace_root), node_id)
    except Exception:
        result.update({
            "effective_provider": "",
            "effective_model": "",
            "effective_base_url": "",
        })
        return result

    providers_payload = cs.get_providers_public()
    provider_blocks = (
        providers_payload.get("providers", {}) if isinstance(providers_payload, dict)
        else getattr(providers_payload, "providers", {})
    )
    provider_configs: dict[str, dict[str, str]] = {}
    for name, cfg in provider_blocks.items():
        provider_configs[str(name)] = {
            "model": _provider_public_value(cfg, "model"),
            "base_url": _provider_public_value(cfg, "base_url"),
        }

    active_provider = str(
        providers_payload.get("active_provider", "") if isinstance(providers_payload, dict)
        else getattr(providers_payload, "active_provider", "")
    ) or "openai"
    default_model = (
        provider_configs.get(active_provider, {}).get("model")
        or provider_configs.get("openai", {}).get("model")
        or ""
    )
    route_session_id = str(result.get("session_id") or session_id or "").strip()
    override = st.get_session_provider_override(route_session_id) or {}
    rp = resolve_provider(
        Path(st.workspace_root),
        node,
        default_model,
        session_override=override,
        provider_configs=provider_configs,
        # [AutoC 2026-06-16] Why: /active_node must mirror the engine runner's
        # provider selection. How: use config.yaml provider as the default channel
        # for nodes without node.provider. Purpose: the header shows the same
        # provider/model that the next task will use.
        default_provider_type=active_provider,
    )
    result.update({
        "effective_provider": rp.provider_type,
        "effective_model": rp.model,
        "effective_base_url": rp.base_url or "",
        "node_provider": node.provider or "",
        "node_model": node.model or "",
    })
    return result


def _conversation_message_to_compact_dict(message: Any) -> dict[str, Any]:
    """Convert ConversationStore rows to the dict shape expected by compact."""
    # [2026-06-06] Why: the API reads persisted Message objects, while the shared
    # compact planner receives the in-memory dict shape used by the engine. How:
    # preserve role/content/tool fields and mirror source_task_id into _meta.
    # Purpose: API-triggered compaction sees the same task boundaries as engine
    # manual and automatic compaction.
    if isinstance(message, dict):
        raw = dict(message)
    else:
        to_dict = getattr(message, "to_dict", None)
        raw = dict(to_dict()) if callable(to_dict) else {
            "role": getattr(message, "role", "unknown"),
            "content": getattr(message, "content", ""),
            "message_type": getattr(message, "message_type", ""),
            "meta": getattr(message, "meta", {}),
            "source_task_id": getattr(message, "source_task_id", ""),
            "tool_calls": getattr(message, "tool_calls", []),
            "tool_call_id": getattr(message, "tool_call_id", ""),
            "name": getattr(message, "name", ""),
            "ephemeral": getattr(message, "ephemeral", False),
        }

    compact_message: dict[str, Any] = {
        "role": str(raw.get("role") or "unknown"),
        "content": raw.get("content", ""),
    }
    if raw.get('id'):
        compact_message['id'] = raw['id']
    raw_meta = raw.get("_meta") if isinstance(raw.get("_meta"), dict) else raw.get("meta")
    meta = dict(raw_meta) if isinstance(raw_meta, dict) else {}
    source_task_id = str(raw.get("source_task_id") or "").strip()
    if source_task_id:
        meta.setdefault("source_task_id", source_task_id)
    message_type = str(raw.get("message_type") or "").strip()
    if message_type:
        compact_message["message_type"] = message_type
        meta.setdefault("message_type", message_type)
    if meta:
        compact_message["_meta"] = meta
    if raw.get("ephemeral") or raw.get("_dynamic"):
        compact_message["_dynamic"] = True
    if isinstance(raw.get("tool_calls"), list) and raw.get("tool_calls"):
        compact_message["tool_calls"] = raw.get("tool_calls")
    if raw.get("tool_call_id"):
        compact_message["tool_call_id"] = str(raw.get("tool_call_id") or "")
    if raw.get("name"):
        compact_message["name"] = str(raw.get("name") or "")
    return compact_message


# [WS events 2026-05-17] Why: WebSocket clients should keep long-lived event
# streams through proxies. How: send an application-level ping at this cadence
# when no EventLog row is available. Purpose: avoid idle timeout without changing
# the EventLog schema.
_WS_HEARTBEAT_SEC = 30.0

# [2026-06-03] Why: clients may send an optional initial message for backward
# compat; the server consumes and ignores it. How: brief timeout, then proceed.
_WS_INITIAL_MESSAGE_TIMEOUT_SEC = 0.5
_WS_MAX_EVENT_BYTES = MAX_EVENT_BYTES  # Diagnostic frames only; delivery is lossless.


async def _send_ws_json(websocket: WebSocket, payload: dict[str, Any]) -> None:
    await websocket.send_text(websocket_text(payload))


def _path_matches_template(path: str, template: str) -> bool:
    """Segment-wise match of a concrete path against a route template.

    Why: public plugin routes may be templates carrying ``{name}`` or
    ``{name:path}`` segments (e.g. static file routers); the auth middleware's
    literal set-membership check never matches those against real request
    paths. How: split both sides on "/"; a ``{name}`` segment matches exactly
    one path segment, a ``{name:path}`` segment (must be last) matches the
    remaining one-or-more segments. Purpose: ``public=True`` declarations
    stay exempt regardless of route shape.
    """
    ps = path.split("/")
    ts = template.split("/")
    i = 0
    for j, seg in enumerate(ts):
        if seg.startswith("{") and seg.endswith(":path}"):
            return j == len(ts) - 1 and i < len(ps)
        if i >= len(ps):
            return False
        if seg.startswith("{") or seg == ps[i]:
            i += 1
        else:
            return False
    return i == len(ps)


class _DesktopWebFiles(StaticFiles):
    def file_response(
        self, full_path: os.PathLike, stat_result: os.stat_result, scope: Scope, status_code: int = 200,
    ) -> Response:
        if Path(full_path).suffix.lower() not in {'.html', '.js', '.css'}:
            return super().file_response(full_path, stat_result, scope, status_code)
        # An in-place update may preserve both size and timestamp. Do not let
        # an old WebView validator turn the new entry point into a 304.
        return FileResponse(full_path, stat_result=stat_result, status_code=status_code,
                            headers={'Cache-Control': 'no-store'})


def create_app(
    *,
    state: SupervisorState,
    process_manager: ProcessManager | None,
    config_store: ConfigStore,
) -> FastAPI:
    app = FastAPI(title="Clonoth Supervisor", version="0.1.0")
    app.state.state = state
    app.state.process_manager = process_manager
    app.state.config_store = config_store
    origins = web_access.allowed_origins(config_store)
    if not hasattr(state, "remote_workers"):
        state.remote_workers = RemoteWorkerManager(
            workspace_root=state.workspace_root, eventlog=state.eventlog, send_json=_send_worker_ws_json,
            on_tools_changed=state.bump_tools_reload,
        )
    app.state.remote_workers = state.remote_workers
    from .worker_api import install_worker_settings
    install_worker_settings(app)

    # ── Global auth middleware ──────────────────────────────────────────
    # [AutoC 2026-08-16] Why: many /v1/ endpoints were unprotected, exposing
    # message injection (/v1/inbound), config leaks (/v1/config), session
    # enumeration (/v1/sessions), and engine internals to unauthenticated
    # callers on the public internet. How: a single middleware requires
    # admin token (Bearer or JWT) for ALL /v1/ HTTP routes. Individual
    # endpoint-level verify_admin_token calls remain as defense-in-depth.
    # Purpose: close the entire unauthenticated API attack surface at once
    # without modifying 40+ endpoint signatures.
    # Paths that must remain accessible without credentials (pre-login).
    _AUTH_EXEMPT_PATHS = {
        "/v1/admin/auth/status",
        "/v1/admin/auth/setup",
        "/v1/admin/auth/login",
        "/v1/health",
        # A browser form cannot send a Bearer header. This exact endpoint
        # accepts only a single-use file grant, never a path or an API token.
        "/v1/attachments/download",
    }
    # [AutoC 2026-08-20] 插件路由面用 public=True 写入此集合；中间件闭包持有
    # 同一对象引用，运行期新增的公开路径立即生效，无需重建中间件。
    app.state.auth_exempt_paths = _AUTH_EXEMPT_PATHS
    app.state.panel_auth = PanelAuth(app)

    @app.middleware("http")
    async def _auth_middleware(request: Request, call_next):
        path = request.url.path
        # [AutoC 2026-08-22] Why: public plugin routes can be templates with
        # {param}/{param:path} segments (static panel routers); literal set
        # membership never matches real request paths against them. How: fall
        # back to segment-wise template matching for entries containing '{'.
        # Purpose: public=True declarations stay exempt regardless of route shape.
        is_exempt = path in _AUTH_EXEMPT_PATHS or any(
            "{" in pattern and _path_matches_template(path, pattern)
            for pattern in _AUTH_EXEMPT_PATHS
        )
        if path.startswith("/v1/") and not is_exempt:
            try:
                verify_admin_token(request)
            except HTTPException:
                if app.state.panel_auth.permits(request):
                    return await call_next(request)
                return Response(
                    content=json.dumps({"detail": "Unauthorized"}),
                    status_code=401,
                    media_type="application/json",
                )
        if path.startswith("/v1/") and not web_access.permits_origin(request, origins):
            return Response(status_code=403)
        return await call_next(request)

    # Registered last so preflight runs before auth and an allowed client can
    # read 401 responses. Cross-origin requests use Bearer auth, never cookies.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "Range"],
        expose_headers=["Content-Disposition", "Content-Range"],
    )

    @app.on_event("startup")
    async def _remote_workers_startup() -> None:
        # [AutoC 2026-08-01] Start the Supervisor-side stale heartbeat reaper.
        # Why: a worker may disappear without a clean WebSocket close. How: run the
        # manager's background loop with FastAPI startup. Purpose: stale workers are
        # removed and their calls fail instead of waiting forever.
        mgr: RemoteWorkerManager = app.state.remote_workers
        await mgr.start()

    @app.on_event("shutdown")
    async def _remote_workers_shutdown() -> None:
        # [AutoC 2026-08-01] Stop remote worker runtime state on application shutdown.
        # Why: background tasks and pending calls belong to this app instance. How:
        # cancel the manager's reaper and mark connected workers offline. Purpose:
        # tests and process restarts do not leak async tasks.
        mgr: RemoteWorkerManager = app.state.remote_workers
        await mgr.stop()

    @app.get("/v1/health", response_model=HealthOut)
    async def health() -> HealthOut:
        st: SupervisorState = app.state.state
        uptime = (_now() - st.started_at).total_seconds()
        return HealthOut(
            run_id=st.eventlog.run_id, started_at=st.started_at,
            uptime_seconds=uptime,
        )

    @app.get("/v1/config", response_model=AppConfigPublic)
    async def get_config() -> AppConfigPublic:
        cs: ConfigStore = app.state.config_store
        return cs.get_public()

    @app.get("/v1/config/openai", response_model=OpenAIConfigPublic)
    async def get_openai_config_public() -> OpenAIConfigPublic:
        cs: ConfigStore = app.state.config_store
        return cs.get_openai_public()

    @app.get("/v1/config/openai/secret", response_model=OpenAIConfigSecret)
    async def get_openai_config_secret(request: Request) -> OpenAIConfigSecret:
        verify_admin_token(request)
        cs: ConfigStore = app.state.config_store
        return cs.get_openai_secret()

    @app.post("/v1/config/openai", response_model=AppConfigPublic)
    async def update_openai_config(body: OpenAIConfigUpdateIn, request: Request) -> AppConfigPublic:
        verify_admin_token(request)
        cs: ConfigStore = app.state.config_store
        st: SupervisorState = app.state.state

        out = cs.update_openai(body)
        st.eventlog.append(
            session_id="__system__",
            component="supervisor",
            type_="config_updated",
            payload={
                "provider": out.provider,
                "openai": out.openai.model_dump(mode="json"),
                "ts": _now().isoformat(),
            },
        )
        return out

    @app.post("/v1/config/reload", response_model=ConfigReloadOut)
    async def reload_config(request: Request) -> ConfigReloadOut:
        verify_admin_token(request)
        cs: ConfigStore = app.state.config_store
        st: SupervisorState = app.state.state

        cs.reload()
        out = cs.get_public()
        st.eventlog.append(
            session_id="__system__",
            component="supervisor",
            type_="config_reloaded",
            payload={"ts": _now().isoformat()},
        )
        return ConfigReloadOut(ok=True, config=out)

    # ================================================================
    #  Multi-provider config API
    # ================================================================

    # [2026-06-07] Why: PUT/DELETE/set-active responses were missing the
    # registered provider list, causing the frontend dropdown to disappear
    # after any mutation. How: extract a helper that appends registered to
    # every provider response. Purpose: the add-channel dropdown persists.
    def _with_registered(result: dict[str, Any]) -> dict[str, Any]:
        from providers import registry as provider_registry
        result["registered"] = provider_registry.list()
        return result

    @app.get("/v1/config/providers")
    async def get_providers(request: Request) -> dict[str, Any]:
        verify_admin_token(request)
        cs: ConfigStore = app.state.config_store
        return _with_registered(cs.get_providers_public())

    @app.put("/v1/config/providers/{name}")
    async def upsert_provider(name: str, body: ProviderUpdateIn, request: Request) -> dict[str, Any]:
        verify_admin_token(request)
        from providers import registry as provider_registry
        if name not in provider_registry.list():
            raise HTTPException(status_code=400, detail=f"Unknown provider '{name}'. Available: {provider_registry.list()}")
        cs: ConfigStore = app.state.config_store
        return _with_registered(cs.upsert_provider(name, base_url=body.base_url, api_key=body.api_key, model=body.model))

    @app.delete("/v1/config/providers/{name}")
    async def delete_provider(name: str, request: Request) -> dict[str, Any]:
        verify_admin_token(request)
        cs: ConfigStore = app.state.config_store
        try:
            return _with_registered(cs.delete_provider(name))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.put("/v1/config/active-provider")
    async def set_active_provider(body: ActiveProviderIn, request: Request) -> dict[str, Any]:
        verify_admin_token(request)
        cs: ConfigStore = app.state.config_store
        try:
            return _with_registered(cs.set_active_provider(body.provider))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.put("/v1/config/fallbacks")
    async def update_fallbacks(body: FallbacksUpdateIn, request: Request) -> dict[str, Any]:
        verify_admin_token(request)
        from providers import registry as provider_registry
        available = provider_registry.list()
        for idx, fb in enumerate(body.fallbacks):
            if not isinstance(fb, dict):
                raise HTTPException(status_code=400, detail=f"fallbacks[{idx}] must be an object")
            prov = str(fb.get("provider") or "").strip()
            if not prov:
                raise HTTPException(status_code=400, detail=f"fallbacks[{idx}].provider is required")
            if prov not in available:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unknown fallback provider '{prov}' at index {idx}. Available: {available}",
                )
        cs: ConfigStore = app.state.config_store
        try:
            return _with_registered(cs.update_fallbacks(body.fallbacks))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.post("/v1/attachments/upload")
    async def upload_attachment(
        request: Request,
        file: UploadFile = File(...),
        conversation_key: str = Query("default"),
    ) -> dict[str, Any]:
        """Upload a file attachment. Returns path relative to workspace root."""
        verify_admin_token(request)
        st: SupervisorState = app.state.state
        safe_key = conversation_key.replace(":", "_").replace("/", "_").replace("\\", "_").replace("..", "_")
        att_dir = st.workspace_root / "data" / "attachments" / safe_key
        att_dir.mkdir(parents=True, exist_ok=True)

        ext = Path(file.filename or "file").suffix or ""
        unique_name = f"{int(time.time())}_{os.urandom(6).hex()}{ext}"
        save_path = att_dir / unique_name

        content = await file.read()
        if len(content) > 50 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="File too large (max 50MB)")
        save_path.write_bytes(content)

        # Attachment references use forward slashes on every platform, including Windows.
        rel_path = save_path.relative_to(st.workspace_root).as_posix()
        from engine.attachments import inspect_raster_image_bytes, _is_claimed_raster_image, _guess_mime
        real_img_mime, img_err = inspect_raster_image_bytes(content)
        if real_img_mime:
            return {
                "path": rel_path,
                "name": file.filename or unique_name,
                "size": len(content),
                "mime_type": real_img_mime,
                "type": "image",
            }
        raw_mime = file.content_type or _guess_mime(ext) or "application/octet-stream"
        claimed_img = _is_claimed_raster_image(ext, raw_mime, "")
        out_att: dict[str, Any] = {
            "path": rel_path,
            "name": file.filename or unique_name,
            "size": len(content),
            "mime_type": raw_mime if not raw_mime.startswith("image/") or ext.lower() == ".svg" else "application/octet-stream",
            "type": "file",
        }
        if claimed_img:
            out_att["invalid_image"] = True
            out_att["invalid_image_reason"] = img_err
        return out_att

    @app.get("/v1/sessions/{session_id}/file")
    async def session_file(
        session_id: str,
        path: str = Query(..., description="File path (workspace-relative or absolute)"),
        request: Request = None,
        source: str = "",
    ) -> FileResponse:
        """Serve a file scoped to a session's workspace.

        Security model:
          1. Admin token required (same as other session endpoints).
          2. The file must be inside the session's workspace directory,
             OR inside workspace_root/data/ (attachments, artifacts, temp).
          3. Paths outside both scopes are rejected with 403.

        This is the single file-serving endpoint for the web frontend and
        future IDE plugins. Files are resolved relative to the session's
        workspace; absolute paths are also accepted but still checked.
        Use source=attachment with a relative data/attachments/ path to
        select the runtime copy even if the project has a file of that name.
        """
        verify_admin_token(request)
        return FileResponse(authorized_file(session_id, path, source))

    def authorized_file(session_id: str, path: str, source: str) -> Path:
        st: SupervisorState = app.state.state
        raw_path = str(path or "").replace("\\", "/").strip()
        if not raw_path or "\x00" in raw_path:
            raise HTTPException(status_code=400, detail="invalid file path")

        # ── Resolve session workspace ──
        ws_root = st.workspace_root.resolve()
        session_workspace: Path | None = None
        ws_info = st.get_session_workspace(session_id.strip())
        if ws_info and ws_info.get("path"):
            session_workspace = Path(ws_info["path"]).resolve()

        from engine.attachments import _is_protected_data_target, resolve_session_file_path

        try:
            target = resolve_session_file_path(
                raw_path, ws_root, session_workspace, runtime_attachment=source == "attachment",
            )
        except (OSError, RuntimeError, ValueError):
            raise HTTPException(status_code=403, detail="invalid file path") from None
        if not target.is_file():
            raise HTTPException(status_code=404, detail="file not found")

        from .types import SafetyLevel as _SL

        # Runtime copies must also respect customized read_file restrictions.
        _data_dir = (ws_root / "data").resolve()
        if target.is_relative_to(_data_dir):
            _rel_data = target.relative_to(_data_dir)
            if _is_protected_data_target(_rel_data) or target.stat().st_nlink > 1:
                raise HTTPException(status_code=403, detail="protected runtime data file")
            if _rel_data.parts[0] != "attachments":
                return target
            policy_workspace = ws_root
        elif session_workspace:
            try:
                st._validate_session_workspace_path(str(session_workspace))
                target.relative_to(session_workspace)
            except ValueError:
                raise HTTPException(status_code=403, detail="file outside session workspace")
            policy_workspace = session_workspace
        else:
            raise HTTPException(status_code=403, detail="file outside session workspace")

        decision = st.policy.evaluate_read_file(path=str(target), workspace=policy_workspace)
        if decision.safety_level != _SL.auto:
            raise HTTPException(status_code=403, detail=f"file access restricted ({decision.reason})")
        return target

    # Only the two async handlers below access these grants, on the app's
    # event loop. An unused grant expires before any file is opened.
    downloads: dict[str, tuple[float, str, str, str, Path, str]] = {}

    @app.post("/v1/sessions/{session_id}/download-ticket")
    async def issue_download(request: Request, response: Response, session_id: str,
                             path: str = Query(..., max_length=4096), source: str = Query("", max_length=32),
                             name: str = Body(..., embed=True, max_length=255)) -> dict[str, str]:
        auth_kind = verify_admin_token(request)
        target = authorized_file(session_id, path, source)
        name = name.replace("\\", "/").rsplit("/", 1)[-1].strip().rstrip(".")
        if not name or not name.isprintable():
            raise HTTPException(400, "Invalid download name")
        now = time.monotonic()
        ttl = 30.0
        if auth_kind == "jwt":
            auth = get_web_auth()
            token = request.headers["authorization"][7:].strip()
            payload = auth.verify_jwt(token) if auth else None
            if not payload or (ttl := min(ttl, payload["exp"] - time.time())) <= 0:
                raise HTTPException(401, "Authentication expired")
        if len(downloads) >= 256:
            for key, (expires, *_) in list(downloads.items()):
                if expires <= now:
                    del downloads[key]
            if len(downloads) >= 256:
                raise HTTPException(429, "Too many pending downloads")
        ticket = secrets.token_urlsafe(32)
        downloads[ticket] = (now + ttl, session_id, path, source, target, name)
        response.headers["Cache-Control"] = "no-store"
        return {"ticket": ticket}

    @app.post("/v1/attachments/download")
    async def download_attachment(request: Request) -> FileResponse:
        # Accept just the tiny URL-encoded form. Never log a credential in the URL.
        if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
            raise HTTPException(401, "Invalid download ticket")
        body = b""
        async for chunk in request.stream():
            if len(body) + len(chunk) > 128:
                raise HTTPException(400, "Invalid download form")
            body += chunk
        # token_urlsafe contains only characters that forms send verbatim.
        field, _, ticket = body.decode("latin-1").partition("=")
        grant = downloads.pop(ticket, None) if field == "ticket" else None
        if grant is None or grant[0] <= time.monotonic():
            raise HTTPException(401, "Invalid or expired download ticket")
        _, session_id, path, source, issued_target, name = grant
        target = authorized_file(session_id, path, source)
        if target != issued_target:
            raise HTTPException(403, "Download target changed")
        return FileResponse(target, filename=name, media_type="application/octet-stream", headers={
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff", "X-Accel-Buffering": "no",
        })

    # Legacy redirect: old /v1/attachments/file → new session endpoint
    @app.get("/v1/attachments/file")
    async def attachment_file_legacy(
        path: str = Query(...),
        session_id: str = Query(""),
        request: Request = None,
    ) -> FileResponse:
        """Legacy endpoint — redirects to /v1/sessions/{session_id}/file."""
        verify_admin_token(request)
        sid = session_id.strip() or "_default"
        return await session_file(sid, path=path, request=request)

    async def resolve_entry(action, **kwargs):
        # Node YAML loading and session persistence must not block the ASGI loop.
        try:
            return await asyncio.to_thread(action, **kwargs)
        except KeyError as exc:
            raise HTTPException(404, 'session not found') from exc
        except PermissionError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/v1/inbound", response_model=InboundMessageOut, response_model_exclude_none=True)
    async def inbound(msg: InboundMessageIn, request: Request) -> InboundMessageOut:
        st: SupervisorState = app.state.state
        if "approval_rules" in msg.model_fields_set or msg.user_input:
            verify_admin_token(request)
        direct_session_id = str(msg.session_id or "").strip()
        if direct_session_id:
            # [AutoC 2026-06-18] Direct session inbound is reserved for authenticated
            # web operators. Why: session_id bypasses the normal channel + conversation
            # key lookup and can address internal sessions. How: require Admin Token and
            # verify the session still exists. Purpose: the System session browser can
            # send into a selected session without exposing a public session-id write API.
            verify_admin_token(request)
        session_id = await resolve_entry(
            st.resolve_inbound_session, channel=msg.channel, conversation_key=msg.conversation_key,
            session_id=direct_session_id, entry_node_id=msg.entry_node_id or '', dispatch=bool(msg.dispatch_origin),
        )

        # [2026-06-06] Why: engine dispatch creates agent sessions via /v1/inbound
        # as independent top-level sessions, so session_children() cannot find them
        # and the frontend sidebar loses child nodes after refresh. How: when
        # dispatch_origin carries a parent_session_id, register the newly created
        # agent session as a child of the resolved parent. Purpose: /children API
        # and sidebar child-node tree stay consistent.
        if msg.dispatch_origin and isinstance(msg.dispatch_origin, dict):
            _dispatch_parent = str(msg.dispatch_origin.get("parent_session_id") or "").strip()
            if _dispatch_parent and session_id != _dispatch_parent:
                with st._lock:
                    # Resolve entry branch to durable parent
                    _resolved_parent = st._route_session_id_for_session_locked(_dispatch_parent)
                    if not _resolved_parent:
                        _resolved_parent = _dispatch_parent
                    st.parent_children.setdefault(_resolved_parent, set()).add(session_id)
                    # Ensure parent_session_id, is_child, node_id are set on the
                    # registry entry. Unlike get_or_create_child_session which
                    # creates via on_child_session_created, inbound dispatch reuses
                    # sessions created by get_or_create_session. Patch the existing
                    # registry entry in place to avoid overwriting channel/ck.
                    _entry_node = str(msg.entry_node_id or "").strip()
                    _ctx_mode = str(msg.dispatch_context_mode or "").strip()
                    _reg = st._session_store._registry.get(session_id)
                    if isinstance(_reg, dict):
                        _reg.setdefault("is_child", True)
                        _reg["parent_session_id"] = _resolved_parent
                        # [2026-09-14] Why: 该条目由 get_or_create_session 创建，
                        # 不走 on_child_session_created，可能缺 last_active_at，
                        # 导致 24h TTL 与 session_children 的宽限判定只能退回
                        # created_at。How: 缺失时补当前时间，后续由终态写回刷新。
                        # Purpose: registry 字段与正常子会话保持一致。
                        _reg.setdefault("last_active_at", datetime.now(timezone.utc).isoformat())
                        if _entry_node:
                            _reg["node_id"] = _entry_node
                        if _ctx_mode:
                            _reg["context_mode"] = _ctx_mode
                        st._session_store._flush()

                    # [AutoC 2026-09-13] Inherit parent workspace for dispatch children.
                    # Why: spawn_worker and dispatch create child sessions via /v1/inbound
                    # but never copy the parent's workspace binding, so children fall back
                    # to the engine install directory and operate on production files.
                    # How: when the child session has no workspace and the resolved parent
                    # does, copy it before any task is created. Purpose: child agents work
                    # in the same workspace as their parent without a race window.
                    _parent_info = st.sessions.get(_resolved_parent)
                    _child_info = st.sessions.get(session_id)
                    if (
                        _parent_info is not None
                        and _child_info is not None
                        and getattr(_parent_info, "workspace", None)
                        and not getattr(_child_info, "workspace", None)
                    ):
                        _child_info.workspace = dict(_parent_info.workspace)
                        st._session_store.update_workspace(session_id, _child_info.workspace)

        # [2026-05-28] 异步 dispatch 统一走 inbound：透传新增的 dispatch 字段到 payload。
        # 为什么：model_dump() 已包含这些字段，但 record_inbound_message_event 依赖
        #   payload dict 来传递给 _create_entry_task_for_inbound_locked。
        # 怎么改：无需额外处理，Pydantic model_dump 已包含新字段。
        # 目的：确保 dispatch_origin/dispatch_context_mode/dispatch_fork_from_session
        #   能通过 event payload 传递到 task 创建逻辑。
        # [2026-06-16] Why: welcome-page model selection must be persisted before
        # the entry task is created so the worker reads the correct provider on the
        # first run. How: apply the optional provider_override right after session
        # creation and before record_inbound_message_event. Purpose: no race between
        # setting the override and the task picking it up.
        if msg.provider_override and isinstance(msg.provider_override, dict):
            st.set_session_provider_override(session_id, msg.provider_override)
        if "approval_rules" in msg.model_fields_set:
            st.set_session_approval_rules(session_id, msg.approval_rules)

        runtime = getattr(st, "execution_runtime", None)
        if runtime is not None and msg.user_input and not msg.dispatch_origin:
            try:
                handled = runtime.handle_input(session_id, msg.text, msg.request_id or msg.message_id or str(uuid.uuid4()))
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
            if handled is not None:
                return InboundMessageOut(session_id=session_id, inbound_seq=handled["inbound_seq"], handled=True, text=handled["text"])
        if msg.dispatch_origin and runtime is not None:
            origin = msg.dispatch_origin
            source = st.tasks.get(str(origin.get("origin_task_id") or ""))
            if source is not None:
                if source.execution_id and origin.get("origin_execution_id") != source.execution_id:
                    raise HTTPException(409, "stale dispatch source")
                origin["target_generation"] = runtime.session_info(origin.get("parent_session_id", ""))["generation"]

        evt = st.eventlog.append(
            session_id=session_id,
            component="shell",
            type_="inbound_message",
            payload=msg.model_dump(),
        )
        st.record_inbound_message_event(evt)
        inbound_seq = int(evt.get("seq", 0) or 0)
        # The first Web submission can complete before this client has opened its event stream.
        with st._lock:
            info = st.sessions.get(session_id)
            fields = info.title_fields() if info and info.channel == 'web' else {}
        return InboundMessageOut(session_id=session_id, inbound_seq=inbound_seq, accepted=True, **fields)

    @app.get("/v1/inbound/next", response_model=InboundWorkItem)
    async def inbound_next(
        worker_id: str = Query(..., min_length=1),
        lease_sec: float = Query(30.0, ge=1.0, le=600.0),
    ) -> InboundWorkItem:
        st: SupervisorState = app.state.state
        st.mark_engine_seen(worker_id=worker_id)
        item = st.assign_next_inbound(worker_id=worker_id, lease_sec=float(lease_sec))
        if item is None:
            return Response(status_code=204)  # type: ignore[return-value]
        return InboundWorkItem.model_validate(item)

    @app.post("/v1/inbound/{inbound_seq}/ack", response_model=InboundAckOut)
    async def inbound_ack(inbound_seq: int, body: InboundAckIn) -> InboundAckOut:
        st: SupervisorState = app.state.state
        ok = st.ack_inbound(inbound_seq=int(inbound_seq), worker_id=body.worker_id)
        if not ok:
            raise HTTPException(status_code=404, detail="inbound item not found")
        return InboundAckOut(ok=True)

    @app.get("/v1/tasks/next", response_model=Task)
    async def task_next(
        worker_id: str = Query(..., min_length=1),
        lease_sec: float = Query(120.0, ge=1.0, le=3600.0),
    ) -> Task:
        st: SupervisorState = app.state.state
        st.mark_engine_seen(worker_id=worker_id)
        item = st.assign_next_task(worker_id=worker_id, lease_sec=float(lease_sec))
        if item is None:
            return Response(status_code=204)  # type: ignore[return-value]
        return Task.model_validate(item)

    @app.post("/v1/tasks/{task_id}/complete")
    async def task_complete(task_id: str, body: TaskCompleteIn) -> dict[str, Any]:
        st: SupervisorState = app.state.state
        try:
            task = st.complete_task(task_id=task_id, worker_id=body.worker_id, result=dict(body.result or {}), execution_id=body.execution_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if task is None:
            raise HTTPException(status_code=404, detail="task not found")
        return {"ok": True, "task_id": task.task_id, "status": task.status.value}

    @app.get("/v1/tasks/{task_id}/cancelled")
    async def task_cancelled(task_id: str) -> dict[str, Any]:
        st: SupervisorState = app.state.state
        return {"cancelled": st.is_task_cancelled(task_id)}

    @app.post("/v1/tasks/{task_id}/preempt")
    async def task_preempt(task_id: str, request: Request) -> dict[str, Any]:
        """Bot 调用：标记单个 task 为 preempt_requested。"""
        body = {}
        try:
            body = await request.json()
        except Exception:
            pass
        msg = str(body.get("message", "") or "")
        raw_atts = body.get("attachments", [])
        atts = raw_atts if isinstance(raw_atts, list) else []
        st: SupervisorState = app.state.state
        if body.get("user_input") is True:
            verify_admin_token(request)
            task = st.tasks.get(task_id)
            if task is None:
                raise HTTPException(404, "task not found")
            try:
                handled = st.execution_runtime.handle_input(st._route_session_id_for_task_locked(task), msg, str(body.get("request_id") or ""))
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
            if handled is not None:
                return {"ok": True, **handled}
        with st._lock:
            ok = st.preempt_task(task_id, message=msg, attachments=atts)
            if not ok:
                raise HTTPException(status_code=404, detail="task not found or not active")
            if body.get("user_input") is True:
                st.execution_runtime.input_routed(st.tasks[task_id], str(body.get("request_id") or ""), preempt=True)
        return {"ok": True, "task_id": task_id}

    @app.get("/v1/tasks/{task_id}/preempted")
    async def task_preempted(task_id: str) -> dict[str, Any]:
        """Engine 查询：task 是否被请求 preempt。"""
        st: SupervisorState = app.state.state
        return st.is_task_preempted(task_id)

    @app.post("/v1/tasks/{task_id}/preempt_consumed")
    async def task_preempt_consumed(task_id: str, request: Request) -> dict[str, Any]:
        """Engine 读取完 preempt message 后调用，清空 message 防止重复注入。

        [2026-09-13] 可选 body 携带实际消费内容。Why: 无条件全清会丢失消费期间
        并发追加的消息（异步工具结果/子任务回调）。How: engine 传 consumed_message
        与 consumed_attachment_count，旧调用不带 body 时退化为全清保持兼容。
        """
        body: dict[str, Any] = {}
        _has_body = False
        try:
            body = await request.json()
            _has_body = isinstance(body, dict)
        except Exception:
            pass
        # [2026-11-02] 审计修复：严格校验 ACK 参数。
        # Why: 旧实现用 int() 宽容解析，-1 / "1" / true 被静默折算成 0 或 1，
        # 前端或引擎的错参会被当成「消费成功」；越界 count 还会清掉未观察的附件。
        # How: 只接受真 int（排除 bool）且 0 <= count <= 当前已观察附件数，
        # consumed_message 必须是字符串或缺失；任一不满足返回 422 且不改动队列。
        # Purpose: 坏参数不清队列，消费只覆盖引擎实际观察到的前缀。
        consumed_message: str | None = None
        if _has_body and "consumed_message" in body:
            raw_message = body.get("consumed_message")
            if raw_message is not None and not isinstance(raw_message, str):
                raise HTTPException(status_code=422, detail="consumed_message must be a string")
            consumed_message = raw_message
        raw_count = body.get("consumed_attachment_count", 0) if _has_body else 0
        if isinstance(raw_count, bool) or not isinstance(raw_count, int) or raw_count < 0:
            raise HTTPException(
                status_code=422,
                detail="consumed_attachment_count must be a non-negative integer",
            )
        st: SupervisorState = app.state.state
        observed_attachments = st.is_task_preempted(task_id).get("attachments") or []
        if raw_count > len(observed_attachments):
            raise HTTPException(
                status_code=422,
                detail="consumed_attachment_count exceeds observed attachments",
            )
        try:
            result = st.consume_preempt_message(
                task_id,
                consumed_message=consumed_message,
                consumed_attachment_count=raw_count,
                delivery_ids=body.get("delivery_ids"), message_id=str(body.get("message_id") or ""),
                execution_id=str(body.get("execution_id") or ""),
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"ok": True, **result}

    @app.post("/v1/tasks/{task_id}/inputs_admitted")
    async def task_inputs_admitted(task_id: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            return app.state.state.execution_runtime.admit(task_id, body.get("delivery_ids"),
                str(body.get("message_id") or ""), str(body.get("execution_id") or ""))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/v1/sessions/{session_id}/async_tool_result")
    async def session_async_tool_result(session_id: str, request: Request) -> dict[str, Any]:
        """Engine 调用：异步工具完成后注入结果到 session。

        复用子节点三级回退：preempt running → 标记 suspended → 创建 inbound。
        """
        body = {}
        try:
            body = await request.json()
        except Exception:
            pass
        msg = body.get("message", "")
        atts = body.get("attachment_paths", [])
        source_task_id = str(body.get("task_id") or "").strip()
        st: SupervisorState = app.state.state
        if session_id not in st.sessions:
            raise HTTPException(status_code=404, detail="session not found")
        if body.get("async_id"):
            work = st._async_tools.get(str(body["async_id"]))
            if not work or any(body.get(k) != work.get(k) for k in ("execution_id", "target_generation", "boot_id")) or body.get("boot_id") != st.execution_runtime.boot_id:
                raise HTTPException(409, "stale or unknown async result")
            if work.get("task_id") != source_task_id or work.get("session_id") != session_id:
                raise HTTPException(409, "async result source mismatch")
            if not isinstance(body.get("delivery_id"), str) or not body["delivery_id"]:
                raise HTTPException(422, "delivery_id required")
            try:
                result = st.execution_runtime.queue_result(delivery_id=body["delivery_id"],
                    work_id=body["async_id"], origin_task_id=source_task_id, session_id=session_id,
                    text=msg, attachments=[{"path": p} if isinstance(p, str) else p for p in atts],
                    target_generation=body["target_generation"])
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
        else:
            result = st.inject_async_result(session_id, text=msg, attachments=atts, source_task_id=source_task_id)
        if not result.get("ok"):
            raise HTTPException(status_code=500, detail=result.get("error", "unknown"))
        return result

    @app.get("/v1/sessions/{session_id}/running_tasks")
    async def session_running_tasks(session_id: str) -> dict[str, Any]:
        """只读查询。重连时客户端可能先于执行者心跳到达，过期确认由后台统一处理。"""
        st: SupervisorState = app.state.state
        if session_id not in st.sessions:
            raise HTTPException(status_code=404, detail="session not found")
        tasks: list[dict[str, Any]] = []
        with st._lock:
            # [Fork/Merge 2026-05-12] running_tasks 查询主 session 时也返回入口分支任务。
            # 原因：adapter 以后需要在多个并发 branch 中选择显式 preempt 目标。
            # 做法：把主 session 与 parent→branches 索引合并为查询集合。
            # 目的：端点仍以主 session_id 调用，但能观察所有活跃分支。
            session_ids = {session_id, *st._entry_branch_ids_for_parent_locked(session_id)}
            for task in st.tasks.values():
                if task.session_id not in session_ids:
                    continue
                _is_active_suspended = (
                    task.status == TaskStatus.suspended
                    and bool(task.waiting_for_task_id)
                )
                if task.status not in (TaskStatus.running, TaskStatus.pending) and not _is_active_suspended:
                    continue
                _is_async = bool(task.input.get("_async_dispatch"))
                _is_system = bool(task.input.get("_system_task"))
                _is_scheduled = bool(task.input.get("schedule_id"))
                branch_session_id = str(task.input.get("branch_session_id") or "")
                if not branch_session_id and task.session_id != session_id:
                    branch_session_id = task.session_id
                tasks.append({
                    "task_id": task.task_id,
                    "node_id": task.node_id or "",
                    "status": task.status.value,
                    "execution_id": task.execution_id,
                    "current_phase": task.current_phase,
                    "current_detail": task.current_detail,
                    "created_at": task.created_at.isoformat() if task.created_at else "",
                    "caller_task_id": task.caller_task_id or "",
                    "is_user_entry": bool(not task.caller_task_id and not _is_async and not _is_system and not _is_scheduled),
                    "source_inbound_seq": task.source_inbound_seq,
                    "branch_session_id": branch_session_id,
                    "parent_session_id": str(task.input.get("parent_session_id") or (session_id if branch_session_id else "")),
                })
        return {"tasks": tasks}

    # [2026-05-28] 全局按 node_id 查找活跃任务（跨 session）。
    # 为什么：dispatch 到持久节点的任务运行在独立 session 上，调用方不知道目标 session_id。
    # 怎么改：新增端点，遍历所有活跃 task，按 node_id 匹配返回第一个。
    # 目的：支持 preempt_task 跨 session 查找持久节点任务。
    @app.get("/v1/tasks/active-by-node/{node_id}")
    async def global_task_by_node(node_id: str) -> dict[str, Any]:
        """[2026-05-28] 全局查找指定 node_id 的活跃任务（running/pending）。

        遍历所有任务，不限定 session。用于跨 session 定位持久节点任务。
        """
        st: SupervisorState = app.state.state
        with st._lock:
            for task in st.tasks.values():
                if task.node_id != node_id:
                    continue
                if task.status not in (TaskStatus.running, TaskStatus.pending):
                    continue
                return {
                    "task_id": task.task_id,
                    "session_id": task.session_id,
                    "status": task.status.value,
                }
        raise HTTPException(status_code=404, detail=f"no active task for node '{node_id}'")

    # [2026-05-28] 按 node_id 查找 session 中活跃任务。
    # 为什么：preempt_task 原本只接受 task_id（UUID），调用者需知道精确 ID 才能操作。
    # 怎么改：新增端点，遍历 session 内所有活跃 task，按 node_id 匹配返回第一个。
    # 目的：允许 engine 侧用 node_id（如 "bob"）定位子节点任务再执行 preempt。
    @app.get("/v1/sessions/{session_id}/tasks/by-node/{node_id}")
    async def session_task_by_node(session_id: str, node_id: str) -> dict[str, Any]:
        """按 node_id 查找 session 中活跃（running/pending）的 task。"""
        st: SupervisorState = app.state.state
        if session_id not in st.sessions:
            raise HTTPException(status_code=404, detail="session not found")
        with st._lock:
            # 与 running_tasks 端点一致，查询主 session 及其入口分支
            session_ids = {session_id, *st._entry_branch_ids_for_parent_locked(session_id)}
            for task in st.tasks.values():
                if task.session_id not in session_ids:
                    continue
                if task.node_id != node_id:
                    continue
                if task.status not in (TaskStatus.running, TaskStatus.pending):
                    continue
                return {"task_id": task.task_id, "status": task.status.value}
        raise HTTPException(status_code=404, detail=f"no active task for node '{node_id}'")

    @app.post("/v1/tasks/{task_id}/renew_lease")
    async def renew_lease(task_id: str, body: dict[str, Any]) -> dict[str, Any]:
        st: SupervisorState = app.state.state
        worker_id = str(body.get("worker_id") or "").strip()
        lease_sec = float(body.get("lease_sec", 120.0))
        ok = st.renew_lease(task_id, worker_id, lease_sec, str(body.get("execution_id") or ""))
        return {"ok": ok}

    @app.post("/v1/engine/register")
    async def engine_register(body: dict[str, Any]) -> dict[str, Any]:
        """Engine worker registers itself with a generation ID on startup.

        Direction 2: triggers cleanup of orphaned tasks from previous generations.
        Direction 2: triggers cleanup of orphaned tasks from previous generations.
        """
        st: SupervisorState = app.state.state
        worker_id = str(body.get("worker_id") or "").strip()
        generation_id = str(body.get("generation_id") or "").strip()
        if not worker_id or not generation_id:
            raise HTTPException(status_code=400, detail="worker_id and generation_id required")
        result = st.register_engine(worker_id, generation_id)
        return result

    # ------------------------------------------------------------------ #
    #  异步工具登记（engine 生命周期上报 + admin 清单）
    # ------------------------------------------------------------------ #

    @app.post("/v1/async_tools")
    async def async_tool_register(body: dict[str, Any]) -> dict[str, Any]:
        """Engine 调用：登记一个异步工具启动。"""
        st: SupervisorState = app.state.state
        result = st.register_async_tool(body)
        if not result.get("ok"):
            raise HTTPException(409, result.get("error", "registration failed"))
        return result

    @app.post("/v1/async_tools/{async_id}/finish")
    async def async_tool_finish(async_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """Engine 调用：标记异步工具完成或失败。"""
        st: SupervisorState = app.state.state
        result = st.finish_async_tool(async_id, body)
        if not result.get("ok"):
            raise HTTPException(409, result.get("error", "lifecycle rejected"))
        return result

    @app.get("/v1/admin/async_tools")
    async def admin_async_tools(request: Request) -> list[dict[str, Any]]:
        """Admin 查询：当前全部异步工具条目（含 running/lost/done/failed/cancelled）。"""
        verify_admin_token(request)
        st: SupervisorState = app.state.state
        return st.list_async_tools()

    @app.post("/v1/admin/async_tools/{async_id}/cancel")
    async def admin_async_tool_cancel(async_id: str, request: Request) -> dict[str, Any]:
        """Admin 请求取消一个 running 的异步工具；engine 轮询消费。"""
        verify_admin_token(request)
        st: SupervisorState = app.state.state
        result = st.cancel_async_tool(async_id)
        if not result.get("ok"):
            raise HTTPException(status_code=400, detail=result.get("error", "unknown"))
        return result

    @app.get("/v1/async_tools/pending_cancels")
    async def async_tools_pending_cancels(worker_id: str) -> dict[str, Any]:
        """Engine 轮询：拉取并清空该 worker 的待消费取消队列。内部端点，不鉴权。"""
        st: SupervisorState = app.state.state
        return {
            "ok": True,
            "async_ids": st.pull_pending_cancels(worker_id),
            "task_ids": st.pull_pending_task_cancels(worker_id),
        }

    @app.get("/v1/tools/reload-seq")
    async def tools_reload_seq() -> dict[str, Any]:
        st: SupervisorState = app.state.state
        return {"seq": st.tools_reload_seq()}

    @app.post("/v1/tools/reload")
    async def tools_reload_trigger(request: Request) -> dict[str, Any]:
        # [2026-06-16] Require Admin Token for the web-only tools reload write endpoint.
        # Why: this operation changes runtime tool state and was previously callable without auth.
        # How: accept FastAPI Request and reuse verify_admin_token before touching SupervisorState.
        # Purpose: block unauthenticated browser or network callers while preserving endpoint behavior for authenticated web calls.
        verify_admin_token(request)
        st: SupervisorState = app.state.state
        seq = st.bump_tools_reload()
        return {"ok": True, "seq": seq}

    @app.post("/v1/sessions/{session_id}/outbound", response_model=OutboundMessageOut)
    async def session_outbound(session_id: str, body: OutboundMessageIn) -> OutboundMessageOut:
        st: SupervisorState = app.state.state
        try:
            st.append_outbound_message(
                session_id=session_id,
                text=str(body.text or ""),
                attachments=body.attachments,
                source_inbound_seq=body.source_inbound_seq,
                llm_request_id=body.llm_request_id,
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="session not found")
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e) or "bad request")
        except RuntimeError as e:
            raise HTTPException(status_code=409, detail=str(e) or "conflict")
        return OutboundMessageOut(ok=True)

    @app.get("/v1/sessions/{session_id}/events", response_model=list[Event])
    async def session_events(
        session_id: str,
        after_seq: int = Query(0, ge=0),
        limit: int = Query(5000, ge=1, le=5000),
    ) -> list[Event]:
        st: SupervisorState = app.state.state
        evts = st.list_events(session_id=session_id, after_seq=after_seq)
        out: list[Event] = []
        for e in evts:
            # Why: session event payloads can include large task snapshots. How:
            # stop conversion once the requested page size is reached. Purpose:
            # keep per-session polling from serializing the whole memory window.
            if len(out) >= limit:
                break
            try:
                out.append(
                    Event(
                        schema_version=int(e.get("schema_version", 1)),
                        seq=int(e.get("seq", 0)),
                        event_id=str(e.get("event_id")),
                        ts=datetime.fromisoformat(str(e.get("ts"))),
                        run_id=str(e.get("run_id")),
                        session_id=str(e.get("session_id")),
                        component=str(e.get("component")),
                        type=str(e.get("type")),
                        payload=dict(e.get("payload") or {}),
                    )
                )
            except Exception:
                continue
        return out

    async def _authenticate_ws(websocket: WebSocket) -> tuple[bool, Any]:
        """Authenticate WebSocket via Authorization header or first-frame auth JSON."""
        if not web_access.permits_origin(websocket, origins):
            return False, None
        _ws_auth = str(websocket.headers.get("authorization") or "")
        _ws_token = _ws_auth[7:].strip() if _ws_auth.lower().startswith("bearer ") else ""

        def _check_tok(tok: str) -> bool:
            if not tok:
                return False
            _admin = get_admin_token()
            _wa = get_web_auth()
            if _wa and _wa.available and _wa.setup_completed:
                if _wa.verify_jwt(tok) is not None:
                    return True
            return _hmac.compare_digest(tok, _admin)

        if _ws_token:
            return _check_tok(_ws_token), None

        # No header/query token: accept first, wait briefly for {"type":"auth","token":...}
        await websocket.accept()
        try:
            raw = await asyncio.wait_for(websocket.receive_text(), timeout=3.0)
            msg = json.loads(raw)
            if isinstance(msg, dict) and msg.get("type") == "auth":
                if _check_tok(str(msg.get("token") or "").strip()):
                    return True, "__accepted__"
        except Exception:
            pass
        return False, "__accepted__"

    @app.websocket("/v1/sessions/{session_id}/ws")
    async def session_ws(websocket: WebSocket, session_id: str) -> None:
        """Stream durable EventLog rows for one session over WebSocket."""
        ok, state_flag = await _authenticate_ws(websocket)
        if not ok:
            await websocket.close(code=4003, reason="unauthorized")
            return
        st: SupervisorState = app.state.state
        if session_id not in st.sessions:
            await websocket.close(code=4004, reason="session not found")
            return
        if state_flag != "__accepted__":
            await websocket.accept()

        # Subscribe before waiting for the optional initial frame so no event
        # emitted between WS handshake and client catch-up poll can slip through.
        queue = st.eventlog.subscribe(session_id)
        sent_seq = 0
        receive_task: asyncio.Task | None = None
        try:
            try:
                await asyncio.wait_for(
                    websocket.receive_text(),
                    timeout=_WS_INITIAL_MESSAGE_TIMEOUT_SEC,
                )
            except asyncio.TimeoutError:
                pass
            except WebSocketDisconnect:
                return
            except Exception:
                pass

            receive_task = asyncio.create_task(websocket.receive_text())
            while True:
                event_task = asyncio.create_task(queue.get())
                done, _pending = await asyncio.wait(
                    {event_task, receive_task},
                    timeout=_WS_HEARTBEAT_SEC,
                    return_when=asyncio.FIRST_COMPLETED,
                )

                if not done:
                    event_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await event_task
                    await _send_ws_json(websocket, {"type": "ping"})
                    continue

                if event_task in done:
                    evt = event_task.result()
                    try:
                        evt_seq = int(evt.get("seq", 0) or 0)
                    except Exception:
                        evt_seq = 0
                    if evt_seq > sent_seq:
                        await _send_ws_json(websocket, evt)
                        sent_seq = evt_seq
                else:
                    event_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await event_task

                if receive_task in done:
                    try:
                        receive_task.result()
                    except WebSocketDisconnect:
                        break
                    except Exception:
                        break
                    # [WS events 2026-05-17] Why: clients may send harmless control
                    # frames after the initial last_seq. How: consume and ignore the
                    # text, then wait for the next client frame. Purpose: a normal
                    # client message does not terminate the event stream.
                    receive_task = asyncio.create_task(websocket.receive_text())
        except WebSocketDisconnect:
            pass
        finally:
            if receive_task is not None and not receive_task.done():
                receive_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await receive_task
            elif receive_task is not None and receive_task.done():
                with contextlib.suppress(Exception):
                    receive_task.result()
            st.eventlog.unsubscribe(session_id, queue)

    @app.websocket("/v1/ws/worker")
    async def worker_ws(websocket: WebSocket) -> None:
        """Remote worker protocol WebSocket endpoint."""
        # The worker protocol is for device processes, never browser pages.
        if "origin" in websocket.headers:
            await websocket.close(code=1008, reason="browser workers are not supported")
            return
        mgr: RemoteWorkerManager = app.state.remote_workers
        token = ""
        auth_header = str(websocket.headers.get("authorization") or "")
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
        # New credentials must not be accepted in a URL (proxy logs, history).
        if not token:
            token = str(websocket.query_params.get("token") or "").strip()
            if token.startswith(('cln_join_', 'cln_dev_')):
                token = ''

        await websocket.accept()
        connection_id = ""
        try:
            raw = await asyncio.wait_for(websocket.receive_text(), timeout=10.0)
            hello = json.loads(raw)
            if not isinstance(hello, dict):
                hello = {}
        except Exception:
            await _send_worker_ws_json(websocket, {"type": "hello_ack", "accepted": False, "error": "invalid hello"})
            await websocket.close(code=4003, reason="invalid hello")
            return

        ack = await mgr.register_worker(websocket=websocket, token=token, hello=hello)
        if ack.get('accepted'):
            connection_id = ack['connection_id']
        try:
            await _send_worker_ws_json(websocket, ack)
            if not connection_id:
                await websocket.close(code=4003, reason='worker rejected')
                return
            del ack, token
            while True:
                raw = await websocket.receive_text()
                try:
                    message = json.loads(raw)
                except json.JSONDecodeError:
                    logger.warning("invalid remote worker json: connection_id=%s", connection_id)
                    continue
                if isinstance(message, dict):
                    await mgr.handle_worker_message(connection_id, message)
        except WebSocketDisconnect:
            pass
        except Exception:
            logger.exception("remote worker websocket failed: connection_id=%s", connection_id)
        finally:
            if connection_id:
                await mgr.unregister_worker(connection_id, reason="websocket_closed")

    @app.get("/v1/remote/tools", response_model=RemoteToolsOut)
    async def remote_tools() -> RemoteToolsOut:
        mgr: RemoteWorkerManager = app.state.remote_workers
        return RemoteToolsOut(tools=await mgr.list_tools_async())

    @app.post("/v1/remote/scope")
    async def remote_scope(body: dict[str, Any], request: Request) -> dict[str, str]:
        verify_admin_token(request, allow_jwt=False)
        return state.remote_workers.scope_for(body)

    @app.post("/v1/remote/calls", response_model=RemoteCallCreateOut)
    async def remote_call_create(body: RemoteCallCreateIn, request: Request) -> RemoteCallCreateOut:
        mgr: RemoteWorkerManager = app.state.remote_workers
        # Browser users can select devices but cannot fabricate an Engine call.
        verify_admin_token(request, allow_jwt=False)
        try:
            call = await mgr.create_call(
                registered_name=body.registered_name,
                arguments=body.arguments,
                context=body.context,
                timeout_sec=body.timeout_sec,
            )
        except RemoteToolNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RemoteWorkerBusy as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except RemoteWorkerUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return RemoteCallCreateOut(call_id=call.call_id, worker_id=call.worker_id, status=call.status)

    @app.get("/v1/remote/calls/{call_id}/result", response_model=RemoteCallResultOut)
    async def remote_call_result(call_id: str, wait_sec: float = Query(0.0, ge=0.0, le=30.0)) -> Response | RemoteCallResultOut:
        mgr: RemoteWorkerManager = app.state.remote_workers
        try:
            result = await mgr.wait_call_result(call_id, wait_sec)
        except RemoteCallNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if result is None:
            status = await mgr.call_status(call_id)
            return Response(
                content=json.dumps({"ok": True, "call_id": call_id, "worker_id": status.get("worker_id"), "status": status.get("status", "running")}, ensure_ascii=False),
                status_code=202,
                media_type="application/json",
            )
        return RemoteCallResultOut.model_validate(result)

    @app.post("/v1/remote/calls/{call_id}/cancel", response_model=RemoteCallCancelOut)
    async def remote_call_cancel(call_id: str, body: RemoteCallCancelIn) -> RemoteCallCancelOut:
        mgr: RemoteWorkerManager = app.state.remote_workers
        reason = str(body.reason or "task cancelled")
        try:
            await mgr.cancel_call(call_id, reason)
            status = await mgr.call_status(call_id)
        except RemoteCallNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RemoteWorkerUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return RemoteCallCancelOut(call_id=call_id, status=str(status.get("status", "cancel_requested")))

    @app.get("/v1/admin/remote/workers", response_model=list[RemoteWorkerInfo])
    async def admin_remote_workers(request: Request) -> list[RemoteWorkerInfo]:
        verify_admin_token(request)
        mgr: RemoteWorkerManager = app.state.remote_workers
        return [RemoteWorkerInfo.model_validate(item) for item in await mgr.list_workers()]

    @app.websocket("/v1/ws")
    async def global_ws(websocket: WebSocket) -> None:
        """Stream durable EventLog rows for all sessions over WebSocket."""
        ok, state_flag = await _authenticate_ws(websocket)
        if not ok:
            await websocket.close(code=4003, reason="unauthorized")
            return
        st: SupervisorState = app.state.state
        if state_flag != "__accepted__":
            await websocket.accept()

        # Subscribe immediately after accept() before reading the optional initial
        # frame so clients polling /v1/events after sending last_seq have zero gap.
        queue = st.eventlog.subscribe_global()
        sent_seq = 0
        receive_task: asyncio.Task | None = None
        try:
            try:
                initial = await asyncio.wait_for(
                    websocket.receive_text(),
                    timeout=_WS_INITIAL_MESSAGE_TIMEOUT_SEC,
                )
                # Opt-in barrier: the Web client reconciles after subscription,
                # not on TCP open (which precedes first-frame authentication).
                frame = json.loads(initial)
                if isinstance(frame, dict) and frame.get("notification_sync") is True:
                    await _send_ws_json(websocket, {"type": "notification_ready"})
            except asyncio.TimeoutError:
                pass
            except WebSocketDisconnect:
                return
            except Exception:
                pass

            receive_task = asyncio.create_task(websocket.receive_text())
            while True:
                event_task = asyncio.create_task(queue.get())
                done, _pending = await asyncio.wait(
                    {event_task, receive_task},
                    timeout=_WS_HEARTBEAT_SEC,
                    return_when=asyncio.FIRST_COMPLETED,
                )

                if not done:
                    event_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await event_task
                    await _send_ws_json(websocket, {"type": "ping"})
                    continue

                if event_task in done:
                    evt = event_task.result()
                    try:
                        evt_seq = int(evt.get("seq", 0) or 0)
                    except Exception:
                        evt_seq = 0
                    if evt_seq > sent_seq:
                        await _send_ws_json(websocket, evt)
                        sent_seq = evt_seq
                else:
                    event_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await event_task

                if receive_task in done:
                    try:
                        receive_task.result()
                    except WebSocketDisconnect:
                        break
                    except Exception:
                        break
                    # [WS events 2026-05-19] Why: clients may send control frames
                    # after the initial last_seq. How: consume and ignore each text
                    # frame, then wait for another. Purpose: keep global streaming
                    # behavior aligned with the per-session WebSocket endpoint.
                    receive_task = asyncio.create_task(websocket.receive_text())
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            if receive_task is not None and not receive_task.done():
                receive_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await receive_task
            elif receive_task is not None and receive_task.done():
                # [2026-06-03] Why: a finished receive_task whose exception was never
                # retrieved causes 'Task exception was never retrieved' warnings.
                # How: consume the result/exception so Python GC does not warn.
                # Purpose: clean shutdown of the global WS without log noise.
                with contextlib.suppress(Exception):
                    receive_task.result()
            st.eventlog.unsubscribe_global(queue)

    @app.get("/v1/events", response_model=list[Event])
    async def global_events(
        after_seq: int = Query(0, ge=0),
        types: str = Query("", description="comma-separated event types to filter"),
        limit: int = Query(5000, ge=1, le=5000),
        tail: bool = Query(False, description="when true, return the newest `limit` matching events"),
    ) -> list[Event]:
        st: SupervisorState = app.state.state
        evts = st.eventlog.list_all_events(after_seq=after_seq)
        type_filter = {t.strip() for t in types.split(",") if t.strip()} if types else set()
        out: list[Event] = []
        iterable = reversed(evts) if tail else evts
        for e in iterable:
            if type_filter and str(e.get("type")) not in type_filter:
                continue
            if len(out) >= limit:
                break
            try:
                out.append(Event(
                    schema_version=int(e.get("schema_version", 1)),
                    seq=int(e.get("seq", 0)),
                    event_id=str(e.get("event_id")),
                    ts=datetime.fromisoformat(str(e.get("ts"))),
                    run_id=str(e.get("run_id")),
                    session_id=str(e.get("session_id")),
                    component=str(e.get("component")),
                    type=str(e.get("type")),
                    payload=dict(e.get("payload") or {}),
                ))
            except Exception:
                continue
        if tail and len(out) > 1:
            out.reverse()
        return out

    @app.post("/v1/sessions/{session_id}/events")
    async def session_event(session_id: str, ev: HandoffEventIn) -> dict[str, Any]:
        st: SupervisorState = app.state.state
        if session_id not in st.sessions:
            raise HTTPException(status_code=404, detail="session not found")

        if ev.type in {"session_notification", "notification_ready", "session_title_changed"}:
            raise HTTPException(status_code=400, detail="reserved supervisor event")
        transient = ev.type in {"stream_delta", "stream_end", "tool_call_delta"}
        # [tool-stream 2026-05-19] tool_call_delta 是实时展示事件，不写入 JSONL。
        # 原因：参数片段可能很碎，持久化会膨胀事件日志且与 stream_delta 语义一致。
        # 做法：把它加入 supervisor transient 类型集合。
        # 目的：WebSocket 继续实时广播，但磁盘事件日志只保留稳定状态事件。
        if ev.type == "context_usage":
            transient = True
        evt = st.eventlog.append(
            session_id=session_id,
            component="shell",
            type_=ev.type,
            payload=dict(ev.payload or {}),
            transient=transient,
        )
        if ev.type == "outbound_message":
            st.record_outbound_message_event(evt)
        if ev.type in {"intermediate_reply", "assistant_text"}:
            st.execution_runtime.record_reply(evt)
        if ev.type == "context_usage":
            st.update_context_usage(session_id, dict(ev.payload or {}))
        st.execution_runtime.record_activity(evt)
        return {"ok": True}

    def _reader(request: Request) -> str:
        # Never accept a reader name from the client or expose the readers map.
        verify_admin_token(request)
        return notifications.reader_key(getattr(request.state, "auth_user", None))

    @app.get("/v1/sessions/{session_id}/notification")
    async def notification_state(session_id: str, request: Request) -> dict[str, Any]:
        reader = _reader(request)
        with state._lock:
            result = notifications.snapshot(state, session_id, reader)
        if result is None:
            raise HTTPException(status_code=404, detail="web session not found")
        return result

    @app.post("/v1/sessions/{session_id}/read")
    async def mark_session_read(session_id: str, request: Request,
                                seq: int = Body(..., embed=True, gt=0, strict=True)) -> dict[str, Any]:
        reader = _reader(request)
        with state._lock:
            try:
                result = notifications.mark_read(state, session_id, reader, seq)
            except OSError as exc:
                raise HTTPException(status_code=503, detail="read position not saved") from exc
        if result is None:
            raise HTTPException(status_code=404, detail="web session not found")
        return result

    @app.get("/v1/sessions")
    async def list_sessions(
        request: Request,
        channel: str = Query("", description="Filter by channel (e.g. 'web')"),
        type: str = Query("", description="Session type filter; 'web' is shorthand for channel='web'"),
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0, description="Pagination offset applied after filtering and sorting"),
    ) -> list[dict[str, Any]]:
        """List sessions, optionally filtered by channel/type and paginated."""
        st: SupervisorState = app.state.state
        # [2026-09-02] Why: the frontend sidebar only wants web sessions and the
        # system panel needs the true total count. How: 'type' maps the semantic
        # session kind to a channel filter, and 'offset' lets clients page past
        # the limit cap without losing older rows. Purpose: callers no longer
        # silently truncate when total sessions exceed the page limit.
        if not channel and str(type or "").strip().lower() == "web":
            channel = "web"
        results = []
        # [2026-06-06] Why: the frontend needs parent_session_id to distinguish
        # dispatch child sessions from top-level conversations without relying
        # on conversation_key string prefixes. How: look up the session registry
        # for parent_session_id and include it in the response. Purpose: sidebar
        # filtering uses structured metadata instead of fragile naming conventions.
        registry = getattr(st._session_store, "_registry", {})
        with st._lock:
            items = list(st.sessions.items())
            titles = {sid: si.title_fields() for sid, si in items if si.channel == 'web'}
            pending = notifications.pending_counts(st)
            running = notifications.running_sessions(st)
            reader = notifications.reader_key(getattr(request.state, "auth_user", None))
            notices = {sid: notifications.snapshot(st, sid, reader, pending) for sid, si in items
                       if si.channel == "web" and (not channel or channel == "web")}
        for sid, si in items:
            if channel and si.channel != channel:
                continue
            raw = registry.get(sid) if isinstance(registry, dict) else None
            parent_sid = str(raw.get("parent_session_id") or "").strip() if isinstance(raw, dict) else ""
            ws_name = ""
            if isinstance(si.workspace, dict):
                ws_name = str(si.workspace.get("name") or "").strip()
            results.append({
                "session_id": si.session_id,
                "conversation_key": si.conversation_key,
                "channel": si.channel,
                "parent_session_id": parent_sid,
                "member_session": isinstance(raw, dict) and raw.get("member_session") is True,
                "workspace_name": ws_name,
                **titles.get(sid, {}),
                **({"notification": notices[sid], "running": sid in running} if notices.get(sid) else {}),
                "created_at": si.created_at.isoformat() if si.created_at else "",
                "updated_at": si.updated_at.isoformat() if si.updated_at else "",
            })
        # Sort by updated_at desc, most recent first
        results.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
        return results[offset:offset + limit]

    @app.post("/v1/sessions/get_or_create")
    async def get_or_create_session(
        request: Request,
        body: dict[str, Any] = Body(...),
    ) -> dict[str, Any]:
        """Get or create a session by channel + conversation_key. No task created."""
        verify_admin_token(request)
        st: SupervisorState = app.state.state
        channel = str(body.get("channel") or "").strip()
        conv_key = str(body.get("conversation_key") or "").strip()
        if not conv_key:
            raise HTTPException(status_code=400, detail="conversation_key is required")
        if not channel:
            channel = conv_key.split(":", 1)[0] if ":" in conv_key else "unknown"
        if 'entry_node_id' in body:
            session_id = await resolve_entry(st.resolve_inbound_session, channel=channel,
                                             conversation_key=conv_key, entry_node_id=body['entry_node_id'])
        else:
            session_id = st.get_or_create_session(channel=channel, conversation_key=conv_key)
        with st._lock:
            info = st.sessions.get(session_id)
            if info is None:
                raise HTTPException(404, 'session not found')
            return {"session_id": session_id, "conversation_key": conv_key,
                    "entry_node_id": st.get_session_active_node(session_id)['node_id'],
                    **(info.title_fields() if info.channel == 'web' else {})}

    @app.put('/v1/sessions/{session_id}/title')
    async def rename_session(session_id: str, request: Request, body: dict[str, Any] = Body(...)) -> dict[str, str]:
        verify_admin_token(request)
        title = body.get('title')
        if not isinstance(title, str) or not title.strip():
            raise HTTPException(422, '标题不能为空。')
        return await resolve_entry(app.state.state.set_session_title, session_id=session_id,
                                   title=title, source='manual')

    @app.delete("/v1/sessions/{session_id}")
    async def delete_session(session_id: str, request: Request) -> dict[str, Any]:
        """Delete a session and its conversation store."""
        # [2026-06-16] Require Admin Token before deleting session data.
        # Why: deletion removes Supervisor state and durable conversation files.
        # How: add Request injection and verify it before any mutation.
        # Purpose: keep this web-facing destructive endpoint admin-only.
        verify_admin_token(request)
        st: SupervisorState = app.state.state
        if session_id not in st.sessions:
            raise HTTPException(status_code=404, detail="session not found")
        si = st.sessions[session_id]
        runtime = getattr(st, "execution_runtime", None)
        if runtime is not None:
            with st._lock:
                runtime.session_removed(session_id)
                st._cancel_session_tasks_locked(session_id)
        # Remove from sessions and conversation_map
        with st._lock:
            del st.sessions[session_id]
            conv_key = si.conversation_key
            if conv_key and st.conversation_map.get(conv_key) == session_id:
                del st.conversation_map[conv_key]
        # Delete ConversationStore JSONL
        try:
            from pathlib import Path
            from engine.conversation_store import ConversationStore
            conv_store = ConversationStore(Path(st.workspace_root) / "data" / "conversations")
            conv_store.delete(session_id)
        except Exception:
            pass
        # Clean up node contexts
        try:
            from engine.context_store import cleanup_session_contexts
            cleanup_session_contexts(st.workspace_root, session_id)
        except Exception:
            pass
        # Mark as reset in sessions.json
        try:
            st._session_store.on_session_reset(session_id)
        except Exception:
            pass
        return {"ok": True, "session_id": session_id}

    @app.get("/v1/sessions/{session_id}/messages")
    async def session_messages(session_id: str, limit: int = Query(50, ge=0, le=500)) -> list[dict[str, Any]]:
        st: SupervisorState = app.state.state
        return st.session_messages(session_id=session_id, limit=limit)

    @app.get("/v1/sessions/{session_id}/history")
    async def session_history(
        session_id: str,
        limit: int = Query(0, ge=0, le=10000, description="Max visible messages to return (0=all)."),
        offset: int = Query(0, ge=0, le=100000, description="Offset from the end. 0=latest page. offset=50,limit=50 returns messages 50-99 from the end."),
        task_id: str = Query("", description="Filter messages by source_task_id"),
    ) -> dict[str, Any]:
        """Structured message history from ConversationStore (for web frontend).

        Returns {messages: [...], total: N, has_more: bool}.
        When limit>0, returns a tail-slice window: the last `limit` messages
        starting from `offset` from the end.
        """
        st: SupervisorState = app.state.state
        # Only a successfully fetched latest page can acknowledge offline replies.
        # Capture the cursor BEFORE reading, never after a concurrent completion.
        with st._lock:
            entry = st._session_store._registry.get(session_id, {})
            member_session = entry.get("member_session") is True
            cursor = (entry.get("notification") or {}).get("seq", 0) if not offset and not task_id else 0
        page, total, has_more = await asyncio.to_thread(
            st.session_history_page, session_id=session_id, limit=limit,
            offset=offset, task_id=task_id.strip() or None,
        )
        return {"messages": page, "total": total, "has_more": has_more,
                **({"member_session": True} if member_session else {}),
                **({"notification_seq": cursor} if limit and cursor and page else {})}

    @app.get("/v1/sessions/{session_id}/pending_approvals")
    async def session_pending_approvals(session_id: str) -> list[dict[str, Any]]:
        """Pending approvals for a session (including entry branches)."""
        st: SupervisorState = app.state.state
        with st._lock:
            session_ids = {session_id, *st._entry_branch_ids_for_parent_locked(session_id)}
            results = []
            for a in st.approvals.values():
                if a.status == ApprovalStatus.pending and a.session_id in session_ids:
                    results.append(a.model_dump(mode='json'))
        return results

    @app.get("/v1/sessions/{session_id}/children")
    async def session_children(session_id: str, member_id: str = '') -> list[dict[str, Any]]:
        """List direct children, or verify one member descendant for read-only navigation."""
        # [2026-06-03] Why: frontend childNodes is memory-only and cannot be rebuilt
        # from /history. How: expose the supervisor's durable child-session registry
        # through a small read-only endpoint. Purpose: page refresh restores child
        # status rows and can navigate to each child session's own /history stream.
        st: SupervisorState = app.state.state
        return st.session_children(session_id=session_id, member_id=member_id)

    @app.post("/v1/sessions/{session_id}/cancel")
    async def session_cancel(session_id: str, request: Request) -> dict[str, Any]:
        # [2026-06-16] Require Admin Token for session cancellation.
        # Why: cancelling a session interrupts active work.
        # How: validate the request authorization header before calling cancel_session.
        # Purpose: prevent unauthenticated callers from stopping web tasks.
        verify_admin_token(request)
        st: SupervisorState = app.state.state
        ok = st.cancel_session(session_id)
        if not ok:
            raise HTTPException(status_code=404, detail="session not found")
        return {"ok": True, "session_id": session_id}

    @app.get("/v1/sessions/{session_id}/cancelled")
    async def session_cancelled(session_id: str) -> dict[str, Any]:
        st: SupervisorState = app.state.state
        return {"cancelled": st.is_cancelled(session_id)}

    @app.post("/v1/sessions/{session_id}/cancel/clear")
    async def session_cancel_clear(session_id: str) -> dict[str, Any]:
        st: SupervisorState = app.state.state
        st.clear_cancelled(session_id)
        return {"ok": True}

    @app.post("/v1/conversations/reset")
    async def conversation_reset(body: dict[str, Any], request: Request) -> dict[str, Any]:
        """Reset a conversation, forcing next message to create a new session."""
        # [2026-06-16] Require Admin Token for conversation reset.
        # Why: reset changes the session mapping used by the web UI.
        # How: add Request injection and verify it before reading the reset target.
        # Purpose: avoid unauthenticated resets that would disrupt chat continuity.
        verify_admin_token(request)
        st: SupervisorState = app.state.state
        conv_key = str(body.get("conversation_key") or "").strip()
        if not conv_key:
            raise HTTPException(status_code=400, detail="conversation_key required")
        exclude_session_id = str(body.get("exclude_session_id") or "").strip()
        exclude_task_id = str(body.get("exclude_task_id") or "").strip()
        result = st.reset_conversation(
            conversation_key=conv_key,
            exclude_session_id=exclude_session_id,
            exclude_task_id=exclude_task_id,
        )
        if not result.get("ok"):
            raise HTTPException(status_code=404, detail=result.get("error", "not found"))
        # emit context_reset 事件，通知 bot 侧重置高水位
        old_sid = result.get("old_session_id", "")
        if old_sid:
            st.eventlog.append(
                session_id=old_sid,
                component="supervisor",
                type_="context_reset",
                payload={"conversation_key": conv_key, "reason": "clear"},
            )
        # Also clean up node_contexts for old session
        if old_sid:
            from engine.context_store import cleanup_session_contexts
            try:
                cleaned = cleanup_session_contexts(st.workspace_root, old_sid)
                result["context_files_cleaned"] = cleaned
            except Exception:
                pass
        return result

    @app.post("/v1/tasks/{task_id}/cancel")
    async def task_cancel(task_id: str, request: Request) -> dict[str, Any]:
        """取消单个 task 及其所有子任务链。"""
        # [2026-06-16] Require Admin Token for direct task cancellation.
        # Why: this endpoint can stop a running task by id.
        # How: verify the incoming request before mutating task state.
        # Purpose: keep high-risk task interruption restricted to authenticated admins.
        verify_admin_token(request)
        st: SupervisorState = app.state.state
        result = st.cancel_single_task(task_id)
        if not result.get("ok"):
            raise HTTPException(status_code=404, detail=result.get("error", "cancel failed"))
        return result

    @app.post("/v1/sessions/{session_id}/cancel_active_tasks")
    async def session_cancel_active_tasks(
        session_id: str,
        request: Request,
        exclude_task_id: str = Query(""),
        # [2026-05-28] 可选 node_id 过滤：只取消指定节点的活跃任务。
        # 为什么：有时只想取消某个子节点的任务，而非 session 内全部。
        # 怎么改：新增 query param，透传到 cancel_active_tasks 方法。
        # 目的：更细粒度的任务取消控制。
        node_id: str = Query(""),
    ) -> dict[str, Any]:
        """取消 session 中所有活跃 task。供 AI 工具调用。"""
        verify_admin_token(request)
        st: SupervisorState = app.state.state
        with st._lock:
            # [Fork/Merge 2026-05-17] Why: this endpoint can still be called with
            # a branch id from ToolContext in older workers. How: normalize entry
            # branches to the parent before cancellation. Purpose: sibling branches
            # under the same user conversation are included.
            route_session_id = st._route_session_id_for_session_locked(session_id)
            if route_session_id not in st.sessions:
                raise HTTPException(status_code=404, detail="session not found")
        return st.cancel_active_tasks(
            route_session_id, exclude_task_id=exclude_task_id,
            node_id=node_id or None,
        )

    @app.post("/v1/sessions/{session_id}/switch_node")
    async def session_switch_node(session_id: str, request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """显式切换会话后续消息使用的入口节点。"""
        verify_admin_token(request)
        st: SupervisorState = app.state.state
        cs: ConfigStore = app.state.config_store
        target = body.get('target_node_id')
        if not isinstance(target, str) or not target.strip():
            raise HTTPException(422, 'target_node_id is required')
        result = await resolve_entry(st.switch_session_node, session_id=session_id, target_node_id=target)
        result['node_id'] = result['target_node_id']
        return _resolve_session_active_node_effective(st=st, cs=cs, session_id=session_id, base=result)

    @app.get("/v1/sessions/{session_id}/active_node")
    async def session_active_node(session_id: str) -> dict[str, Any]:
        """查询 session 当前实际使用的入口节点，并返回后端解析后的模型渠道。"""
        st: SupervisorState = app.state.state
        cs: ConfigStore = app.state.config_store
        base = st.get_session_active_node(session_id)
        return _resolve_session_active_node_effective(st=st, cs=cs, session_id=session_id, base=base)

    @app.get("/v1/sessions/{session_id}/approval_rules")
    async def session_approval_rules_get(session_id: str, request: Request) -> dict[str, Any]:
        verify_admin_token(request)
        result = app.state.state.get_session_approval_rules(session_id)
        if result is None:
            raise HTTPException(status_code=404, detail="session not found")
        return result

    @app.put("/v1/sessions/{session_id}/approval_rules")
    async def session_approval_rules_put(session_id: str, request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        verify_admin_token(request)
        try:
            result = app.state.state.set_session_approval_rules(session_id, body)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if result is None:
            raise HTTPException(status_code=404, detail="session not found")
        return result

    @app.delete("/v1/sessions/{session_id}/approval_rules")
    async def session_approval_rules_delete(session_id: str, request: Request) -> dict[str, Any]:
        verify_admin_token(request)
        result = app.state.state.set_session_approval_rules(session_id, None)
        if result is None:
            raise HTTPException(status_code=404, detail="session not found")
        return result

    @app.get("/v1/sessions/{session_id}/provider_override")
    async def session_provider_override_get(session_id: str, request: Request) -> dict[str, Any]:
        """查询 session 级 provider 覆盖配置。"""
        verify_admin_token(request)
        st: SupervisorState = app.state.state
        result = st.get_session_provider_override(session_id)
        if result is None:
            raise HTTPException(status_code=404, detail="session not found")
        return result

    @app.put("/v1/sessions/{session_id}/provider_override")
    async def session_provider_override_put(
        session_id: str,
        request: Request,
        body: dict[str, Any] = Body(...),
    ) -> dict[str, Any]:
        """设置 session 级 provider 覆盖配置。"""
        verify_admin_token(request)
        st: SupervisorState = app.state.state
        # [AutoC 2026-06-01] Why: provider overrides are intentionally generic
        # JSON dictionaries, but the endpoint must reject non-object bodies before
        # they reach SessionInfo. How: FastAPI parses the body and this guard keeps
        # only dict values. Purpose: provider adapters can add fields later while
        # malformed requests get a clear 400 response.
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="provider_override must be a JSON object")
        result = st.set_session_provider_override(session_id, body)
        if result is None:
            raise HTTPException(status_code=404, detail="session not found")
        return result

    @app.delete("/v1/sessions/{session_id}/provider_override")
    async def session_provider_override_delete(session_id: str, request: Request) -> dict[str, Any]:
        """清除 session 级 provider 覆盖配置。"""
        verify_admin_token(request)
        st: SupervisorState = app.state.state
        result = st.clear_session_provider_override(session_id)
        if result is None:
            raise HTTPException(status_code=404, detail="session not found")
        return result

    @app.get("/v1/sessions/{session_id}/workspace")
    async def session_workspace_get(session_id: str, request: Request) -> dict[str, Any]:
        """查询 session 级工作区配置 {name, path}。"""
        verify_admin_token(request)
        st: SupervisorState = app.state.state
        result = st.get_session_workspace(session_id)
        if result is None:
            raise HTTPException(status_code=404, detail="session not found")
        return result

    @app.put("/v1/sessions/{session_id}/workspace")
    async def session_workspace_put(
        session_id: str,
        request: Request,
        body: dict[str, Any] = Body(...),
    ) -> dict[str, Any]:
        """设置 session 级工作区配置 {name, path}。"""
        verify_admin_token(request)
        st: SupervisorState = app.state.state
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="workspace must be a JSON object")
        try:
            result = st.set_session_workspace(session_id, body)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if result is None:
            raise HTTPException(status_code=404, detail="session not found")
        return result

    @app.delete("/v1/sessions/{session_id}/workspace")
    async def session_workspace_delete(session_id: str, request: Request) -> dict[str, Any]:
        """清除 session 级工作区配置。"""
        verify_admin_token(request)
        st: SupervisorState = app.state.state
        result = st.clear_session_workspace(session_id)
        if result is None:
            raise HTTPException(status_code=404, detail="session not found")
        return result

    from .workspace_tree import build_workspace_tree, complete_files, existing_files

    # Identical simultaneous queries share the scan and the encoded response, not a stale cache.
    scan_slots = asyncio.Semaphore(2)
    scans: dict[tuple, asyncio.Task[bytes]] = {}

    def scan_workspace(raw: str, kind: str, paths: tuple[str, ...], depth: int) -> bytes:
        try:
            root = Path(state._validate_session_workspace_path(raw)) if raw else state.workspace_root.resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        if not root.is_dir():
            raise HTTPException(404, 'workspace path not found')
        if kind == 'check':
            payload = {'files': existing_files(root, paths)}
        elif kind == 'complete':
            payload = {'files': complete_files(root, paths[0])}
        elif kind == 'batch':
            payload = {'workspace_path': str(root), 'trees': {
                rel: build_workspace_tree(root, sub_path=rel, max_depth=1) for rel in paths
            }}
        else:
            payload = {'workspace_path': str(root), 'sub_path': paths[0], 'depth': depth,
                       'tree': build_workspace_tree(root, sub_path=paths[0], max_depth=depth)}
        return json.dumps(payload, separators=(',', ':')).encode()

    async def workspace_response(request: Request, session_id: str, kind: str, paths: tuple[str, ...],
                                 depth: int = 1, path: str = '') -> Response:
        verify_admin_token(request)
        if any(len(item) > 4096 for item in paths):
            raise HTTPException(422, 'workspace path too long')
        if not path and session_id:
            path = (state.get_session_workspace(session_id) or {}).get('path') or ''
        key = (path, kind, paths, depth)

        async def run() -> bytes:
            try:
                async with scan_slots:
                    return await asyncio.to_thread(scan_workspace, path, kind, paths, depth)
            finally:
                scans.pop(key, None)

        if key not in scans:
            scans[key] = asyncio.create_task(run())
        # A closed panel must not cancel another caller's shared scan.
        data = await asyncio.shield(scans[key])
        return Response(content=data, media_type='application/json')

    @app.get("/v1/workspace/tree")
    async def workspace_tree(
        request: Request,
        session_id: str = Query("", description="Session ID to resolve workspace from"),
        path: str = Query("", description="Workspace path override (admin only)"),
        sub_path: str = Query("", description="Subdirectory within workspace"),
        depth: int = Query(2, ge=1, le=10, description="Max depth (1-10)"),
    ) -> Response:
        return await workspace_response(request, session_id, 'tree', (sub_path,), depth, path)

    @app.post("/v1/workspace/tree")
    async def workspace_directories(request: Request, session_id: str = '',
                                    directories: list[str] = Body(..., min_length=1, max_length=128)) -> Response:
        return await workspace_response(request, session_id, 'batch', tuple(sorted(set(directories))))

    @app.post("/v1/workspace/files")
    async def workspace_files(request: Request, session_id: str,
                              paths: list[str] = Body(..., min_length=1, max_length=128)) -> Response:
        return await workspace_response(request, session_id, 'check', tuple(sorted(set(paths))))

    @app.get("/v1/workspace/files")
    async def workspace_completion(request: Request, session_id: str = '',
                                   q: str = Query('', max_length=512)) -> Response:
        return await workspace_response(request, session_id, 'complete', (q,))

    @app.get("/v1/sessions/{session_id}/context_window")
    async def session_context_window(session_id: str) -> dict[str, Any]:
        """获取 session 当前上下文窗口的 token 用量信息。"""
        st: SupervisorState = app.state.state
        with st._lock:
            # [Fork/Merge 2026-05-17] Why: context_usage events are emitted on the
            # parent route session while branch sessions are temporary storage.
            # How: normalize entry branches to the parent for this read endpoint.
            # Purpose: get_context_window reports real session usage.
            route_session_id = st._route_session_id_for_session_locked(session_id)
            if route_session_id not in st.sessions:
                raise HTTPException(status_code=404, detail="session not found")
        return await asyncio.to_thread(st.get_session_context_usage, route_session_id)

    @app.post("/v1/sessions/{session_id}/compact")
    async def session_compact(session_id: str, request: Request, body: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        """手动触发上下文压缩。"""
        # [2026-06-16] Require Admin Token for manual context compaction.
        # Why: compaction injects a system operation into the selected session.
        # How: place Request before the optional Body parameter and verify it first.
        # Purpose: protect this web-only write operation without changing its payload shape.
        verify_admin_token(request)
        st: SupervisorState = app.state.state
        raw_body = body or {}
        try:
            raw_keep_recent = int(raw_body.get("keep_recent", 6))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="keep_recent must be an integer")
        keep_recent = max(1, min(20, raw_keep_recent))

        from clonoth_runtime import load_runtime_config, get_bool
        from engine.compact import compact_node, record_compact_failure
        from .task_router import commit_compact_locked
        from engine.compact_flow import prepare_compaction
        from engine.conversation_store import ConversationStore

        def _compact_guard_response(route_sid: str, reason: str, active_task_id: str = "") -> dict[str, Any]:
            # Manual requests bypass automatic cooldown, not session or concurrency checks.
            payload: dict[str, Any] = {
                "status": "skip",
                "session_id": route_sid,
                "task_id": "",
                "keep_recent": keep_recent,
                "reason": reason,
            }
            if active_task_id:
                payload["active_task_id"] = active_task_id
            return payload

        with st._lock:
            route_session_id = st._route_session_id_for_session_locked(session_id)
            if route_session_id not in st.sessions:
                raise HTTPException(status_code=404, detail="session not found")
            session_generation = st._current_session_generation_locked(route_session_id) or 1
            active_compactor = st._find_active_compactor_for_target_locked(route_session_id)
            if active_compactor is not None:
                return _compact_guard_response(
                    route_session_id, "compactor_active", str(active_compactor.task_id or ""),
                )

        # [2026-06-06] Why: the API must not inject a synthetic inbound prompt to
        # make the engine call compact_context. How: read the durable session
        # history directly, convert it to compact input dicts, and ask the shared
        # planner for the compactor payload. Purpose: API, pseudo tool, and
        # automatic compact all use one planning implementation.
        store = ConversationStore(Path(st.workspace_root) / "data" / "conversations")
        messages = [_conversation_message_to_compact_dict(msg) for msg in store.load(route_session_id)]
        cfg = load_runtime_config(st.workspace_root)
        plan = await prepare_compaction(
            messages=messages, workspace_root=st.workspace_root,
            turn_enabled=get_bool(cfg, 'engine.turn_summary.enabled', True),
            target_session_id=route_session_id,
            node_id="api",
            keep_recent=keep_recent,
        )
        if plan.status != "dispatch":
            if plan.status == 'failed':
                record_compact_failure(route_session_id)
            return {
                "status": plan.status,
                "session_id": route_session_id,
                "task_id": "",
                "keep_recent": keep_recent,
                "reason": plan.reason,
            }

        dispatch_input = dict(plan.dispatch_input)
        # [2026-06-06] Why: an API-created compactor task has no suspended caller
        # task for task_router to inspect. How: mark the durable target session on
        # the compactor task input itself. Purpose: standalone compact results can
        # be recognized and written back through the same result router.
        dispatch_input["_compact_apply_to_session_id"] = route_session_id

        with st._lock:
            if route_session_id not in st.sessions:
                raise HTTPException(status_code=404, detail="session not found")
            if (st._current_session_generation_locked(route_session_id) or 1) != session_generation:
                return _compact_guard_response(route_session_id, 'session_changed')
            # A competing request may have started a compactor during planning.
            active_compactor = st._find_active_compactor_for_target_locked(route_session_id)
            if active_compactor is not None:
                return _compact_guard_response(
                    route_session_id, "compactor_active", str(active_compactor.task_id or ""),
                )
            if dispatch_input.get('_compact_mode') == 'snip':
                cr = commit_compact_locked(st, route_session_id, dispatch_input)
                success = not cr.get('error')
                status = 'done' if success else 'skip' if cr.get('skipped') else 'failed'
                st.eventlog.append(session_id=route_session_id, component='supervisor',
                                   type_='compact_skipped' if status == 'skip' else f'compact_{status}',
                                   payload={'success': success, **cr})
                return {'status': status, 'task_id': '', 'session_id': route_session_id,
                        'keep_recent': keep_recent, 'reason': cr.get('error', ''), **cr}
            node_id = compact_node(dispatch_input, cfg)
            child_session_id, _ = st.get_or_create_child_session(route_session_id, node_id, '', 'fresh')
            dispatch_input["child_session_id"] = child_session_id
            dispatch_input["context_mode"] = "fresh"
            dispatch_input["use_context"] = False
            task = st._create_task_locked(
                session_id=route_session_id,
                session_generation=session_generation,
                kind=TaskKind.node,
                node_id=node_id,
                input_data=dispatch_input,
                continuation={},
                source_inbound_seq=None,
                caller_task_id=None,
            )

        return {
            "status": plan.status,
            "session_id": route_session_id,
            "task_id": task.task_id,
            "keep_recent": keep_recent,
        }


    @app.post("/v1/approvals/request", response_model=Approval)
    async def approval_request(inp: ApprovalRequestIn) -> Approval:
        st: SupervisorState = app.state.state
        # [AutoC 2026-05-31] Why: direct approval API callers may know which tool
        # produced the request. How: forward optional identity fields accepted by
        # ApprovalRequestIn. Purpose: both direct and policy-created approvals can
        # render inside ToolCallCard when possible.
        return st.create_approval(
            session_id=inp.session_id,
            operation=inp.operation,
            details=inp.details,
            tool_call_id=inp.tool_call_id,
            node_id=inp.node_id,
            task_id=inp.task_id,
        )

    @app.get("/v1/approvals/{approval_id}", response_model=Approval)
    async def approval_get(approval_id: str) -> Approval:
        st: SupervisorState = app.state.state
        item = st.get_approval(approval_id)
        if item is None:
            raise HTTPException(status_code=404, detail="approval not found")
        return item

    @app.post("/v1/approvals/{approval_id}", response_model=Approval)
    async def approval_decide(approval_id: str, body: ApprovalDecisionIn, request: Request) -> Approval:
        # [2026-06-16] Require Admin Token for approval decisions.
        # Why: allow and deny decisions authorize or block privileged tool execution.
        # How: verify the request before reading or updating the pending approval.
        # Purpose: ensure only authenticated admins can decide web approvals.
        verify_admin_token(request)
        st: SupervisorState = app.state.state
        a = await asyncio.to_thread(st.decide_approval, approval_id=approval_id,
                                    decision=body.decision, comment=body.comment)
        if a is None:
            raise HTTPException(status_code=404, detail="approval not found")
        return a

    @app.post("/v1/ops/request", response_model=OpRequestOut)
    async def ops_request(inp: OpRequestIn) -> OpRequestOut:
        st: SupervisorState = app.state.state
        # [AutoC 2026-05-31] Why: ops/request is the policy path used by tools.
        # How: pass optional tool_call_id/node_id/task_id through to the supervisor
        # state layer. Purpose: approval_requested events can update the active tool
        # card instead of creating a detached approval card.
        return st.request_operation(
            session_id=inp.session_id,
            op=inp.op,
            parameters=inp.parameters,
            tool_call_id=inp.tool_call_id,
            node_id=inp.node_id,
            task_id=inp.task_id,
            workspace=inp.workspace,
            tool_name=inp.tool_name,
        )

    @app.get("/v1/admin/state", response_model=AdminStateOut)
    async def admin_state(request: Request) -> AdminStateOut:
        verify_admin_token(request)
        st: SupervisorState = app.state.state
        return st.admin_state()

    @app.get("/v1/admin/tasks/active")
    async def admin_active_tasks(request: Request) -> list[dict[str, Any]]:
        verify_admin_token(request)
        st: SupervisorState = app.state.state
        active_statuses = {TaskStatus.running, TaskStatus.pending, TaskStatus.suspended}
        result: list[dict[str, Any]] = []
        with st._lock:
            for t in st.tasks.values():
                if t.status not in active_statuses:
                    continue
                # [AutoC 2026-06-04] Why: the System dashboard modal needs task
                # details, but full Task objects include large input/result and
                # continuation payloads. How: return only identifying metadata and
                # timestamps while holding the state lock during iteration. Purpose:
                # operators can inspect active work without leaking heavy payloads or
                # racing concurrent task updates.
                # [AutoC 2026-06-04] Why: operators need enough context to
                # identify a task in the modal, but returning full Task.input can be
                # large or sensitive. How: extract only text/instruction, normalize it
                # to a trimmed string, and cap it at 200 characters. Purpose: the
                # active-task API supports a safe human-readable input preview.
                input_text = str(t.input.get("text") or t.input.get("instruction") or "").strip()
                result.append({
                    "task_id": t.task_id,
                    "session_id": t.session_id,
                    "node_id": t.node_id,
                    "status": t.status.value,
                    "kind": t.kind.value,
                    "created_at": t.created_at.isoformat(),
                    "updated_at": t.updated_at.isoformat(),
                    "worker_id": t.worker_id,
                    "caller_task_id": t.caller_task_id,
                    "input_summary": input_text[:200] if input_text else "",
                    "cancel_requested": t.cancel_requested,
                    "current_phase": t.current_phase,
                    "current_detail": t.current_detail,
                    "last_activity_at": t.last_activity_at.isoformat() if t.last_activity_at else None,
                })
        result.sort(key=lambda x: x["created_at"], reverse=True)
        return result

    @app.post("/v1/admin/restart", response_model=RestartOut)
    async def admin_restart(inp: RestartIn, request: Request) -> RestartOut:
        verify_admin_token(request)
        pm: ProcessManager | None = app.state.process_manager
        st: SupervisorState = app.state.state

        st.eventlog.append(
            session_id="__system__",
            component="supervisor",
            type_="restart_requested",
            payload={
                "target": inp.target,
                "reason": inp.reason,
                "approval_id": inp.approval_id,
                "ts": _now().isoformat(),
            },
        )

        if pm is None:
            raise HTTPException(status_code=503, detail="No process manager is available")
        if getattr(pm, "_restart_pending", False):
            return RestartOut(scheduled=True, target="all")
        try:
            handoff = st.restart_recovery.begin(
                reason=inp.reason or "", task_id=inp.task_id, tool_call_id=inp.tool_call_id,
            )
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=f"Restart handoff could not be saved: {exc}") from exc
        st.eventlog.append(
            session_id="__system__", component="supervisor", type_="engine_restarting",
            payload={"target": "all", "ts": _now().isoformat(), **handoff},
        )

        def _deferred_exit() -> None:
            # [2026-06-07] Why: os._exit(75) skips socket shutdown, atexit
            # handlers, and GC — leaving the port in TIME_WAIT and causing
            # the restart loop. How: stop child processes first, then signal
            # uvicorn to exit gracefully via should_exit. The main thread's
            # run_until_complete returns, main() sees _restart_pending and
            # calls sys.exit(75) which runs atexit (port file cleanup) and
            # closes the server socket properly. Purpose: the restarted
            # process can bind the port immediately.
            time.sleep(1)
            try:
                stopping = list(pm.engines)
                pm.stop_engine()
                still_running = [proc for proc in stopping if proc.popen.poll() is None]
                if still_running:
                    pm.engines = still_running
                    raise RuntimeError("Some Engine processes did not stop; handoff is not sealed")
                st.restart_recovery.finalize()
            except Exception as exc:
                pm._restart_pending = False
                st.eventlog.append(
                    session_id="__system__", component="supervisor", type_="restart_failed",
                    payload={"restart_id": handoff["restart_id"], "error": str(exc),
                             "text": "Restart stopped: process shutdown or task handoff could not be confirmed. Inspect process and storage errors before retrying."},
                )
                return
            _server = getattr(app.state, '_uvicorn_server', None)
            if _server is not None:
                _server.should_exit = True

        if pm is not None:
            pm._restart_pending = True
        threading.Thread(target=_deferred_exit, daemon=True, name="restart-all").start()
        return RestartOut(scheduled=True, target="all")

    # ---- 异步委派 API ----
    @app.post("/v1/tasks/dispatch-async")
    async def dispatch_async(request: Request) -> dict[str, Any]:
        """异步委派子节点：创建子任务后立即返回 task_id，父任务不挂起。"""
        verify_admin_token(request)
        st: SupervisorState = app.state.state
        body = await request.json()

        session_id = str(body.get("session_id") or "").strip()
        session_generation = int(body.get("session_generation", 1))
        node_id = str(body.get("node_id") or "").strip()
        instruction = str(body.get("instruction") or "").strip()
        context_mode = str(body.get("context_mode") or "accumulate").strip()
        context_key = str(body.get("context_key") or "").strip() or None
        source_inbound_seq = body.get("source_inbound_seq")
        caller_node_id = str(body.get("caller_node_id") or "").strip()
        # [Fork/Merge 2026-05-17] Why: newer engine workers include the parent
        # route session when an async dispatch is requested from a branch. How:
        # read it as a fallback for branch index recovery. Purpose: async children
        # are anchored to the durable conversation even if branch indexes are stale.
        parent_session_id = str(body.get("parent_session_id") or "").strip()
        # [2026-04-22] 读取父节点传来的附件列表，透传到 input_data 供 runner.py 消费
        attachments = body.get("attachments")

        if not session_id or not node_id:
            raise HTTPException(status_code=400, detail="session_id and node_id required")
        if session_id not in st.sessions:
            raise HTTPException(status_code=404, detail="session not found")

        input_data: dict[str, Any] = {
            "instruction": instruction,
            "_async_dispatch": True,
            "_caller_node_id": caller_node_id,
            "_execution_origin_task_id": str(body.get("origin_task_id") or ""),
        }
        # [2026-04-22] 将附件列表注入 input_data，runner.py L594 已支持读取 input_data["attachments"]
        if attachments and isinstance(attachments, list):
            input_data["attachments"] = attachments
        if context_key:
            input_data["_context_key"] = context_key

        src_seq: int | None = None
        if source_inbound_seq is not None:
            try:
                src_seq = int(source_inbound_seq)
            except (ValueError, TypeError):
                pass

        with st._lock:
            # [2026-05-14] 异步子任务应挂到 parent session 而非 caller 的 branch。
            # 问题：caller 跑在 entry branch 上，caller finish 后 branch 被清理，
            # 导致异步子任务被连带 cancelled。
            # 修复：如果 session_id 是 entry branch，追溯到 parent session。
            # 子任务完成后 _inject_async_dispatch_result_locked 会往 parent 注入
            # inbound 并 fork 新 branch 处理结果，路径不受影响。
            st._ensure_entry_branch_indexes_locked()
            _task_session_id = session_id
            _task_generation = session_generation
            _parent_of_branch = st.entry_branch_parents.get(session_id)
            if not _parent_of_branch and parent_session_id:
                # [Fork/Merge 2026-05-17] Why: a restarted supervisor may have to
                # infer branch ancestry from the request payload or sessions.json.
                # How: trust parent_session_id only when the supplied session is an
                # entry branch for that parent. Purpose: avoid misrouting ordinary
                # child sessions while recovering branch async dispatch routing.
                if st._is_entry_branch_session_locked(session_id, parent_session_id=parent_session_id):
                    _parent_of_branch = parent_session_id
            if _parent_of_branch:
                _task_session_id = _parent_of_branch
                _task_generation = st._current_session_generation_locked(_task_session_id) or 1

            # Child Session 隔离（Phase B）：async dispatch 也走 child session
            _child_sid, _is_new = st.get_or_create_child_session(
                _task_session_id, node_id, context_key or "", context_mode,
            )
            input_data["child_session_id"] = _child_sid
            input_data["context_mode"] = context_mode
            input_data["use_context"] = False
            if context_mode == "fork":
                input_data["fork_from_session_id"] = _task_session_id
            # 审计报告 Step 1（2026-04-16）：删除 async dispatch 的 accumulate fallback。
            # engine/runner.py:514 在 child_session_id 非空时会无条件清空 context_ref，
            # 此 fallback 注入永远不会被消费，属于兼容期死代码。

            task = st._create_task_locked(
                session_id=_task_session_id,
                session_generation=_task_generation,
                kind=TaskKind.node,
                node_id=node_id,
                input_data=input_data,
                continuation={},
                source_inbound_seq=src_seq,
                caller_task_id=None,
            )

        return {"ok": True, "task_id": task.task_id}
    admin_router = create_admin_router(workspace_root=state.workspace_root)
    app.include_router(admin_router, prefix="/v1/admin/config")

    # ---- Web JWT auth 初始化 ----
    _data_dir = state.workspace_root / "data"
    init_web_auth(_data_dir)
    from .instance_host import install_instance_access
    install_instance_access(app, _data_dir)

    # 认证校验端点：前端用来验证 token/JWT 是否正确
    @app.get("/v1/admin/auth/check")
    async def admin_auth_check(request: Request) -> dict[str, Any]:
        try:
            verify_admin_token(request)
        except HTTPException:
            raise HTTPException(status_code=401, detail="Unauthorized")
        return {"ok": True}

    # Web JWT 设置状态查询（无需认证，前端决定显示登录还是设置页面）
    @app.get("/v1/admin/auth/status")
    async def admin_auth_status() -> dict[str, Any]:
        wa = get_web_auth()
        if not wa or not wa.available:
            return {"mode": "token", "setup_completed": False, "jwt_available": False}
        return {
            "mode": "jwt" if wa.setup_completed else "setup",
            "setup_completed": wa.setup_completed,
            "jwt_available": True,
        }

    _login_failures: dict[str, list[float]] = {}
    _login_lock = threading.Lock()
    _LOGIN_WINDOW_SEC = 60.0
    _LOGIN_MAX_FAILURES = 8

    def _client_key(request: Request) -> str:
        peer = str(request.client.host if request.client else "").strip()
        if peer in {"127.0.0.1", "::1", "localhost", "testclient", ""}:
            fwd = str(request.headers.get("x-forwarded-for") or "").strip()
            if fwd:
                parts = [p.strip() for p in fwd.split(",") if p.strip()]
                if parts:
                    return parts[-1]
            real_ip = str(request.headers.get("x-real-ip") or "").strip()
            if real_ip:
                return real_ip
        return peer or "unknown"

    # Web JWT 初始化设置（只能调用一次）
    @app.post("/v1/admin/auth/setup")
    async def admin_auth_setup(request: Request) -> dict[str, Any]:
        wa = get_web_auth()
        if not wa or not wa.available:
            raise HTTPException(status_code=501, detail="JWT not available (missing bcrypt/PyJWT)")
        if wa.setup_completed:
            raise HTTPException(status_code=409, detail="Setup already completed")
        body = await request.json()
        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")
        expire_hours = int(body.get("jwt_expire_hours", 720))
        result = await asyncio.to_thread(
            wa.setup, username, password, jwt_expire_hours=expire_hours,
        )
        if not result.get("ok"):
            if result.get("error") == "already configured":
                raise HTTPException(status_code=409, detail="Setup already completed")
            raise HTTPException(status_code=400, detail=result.get("error", "setup failed"))
        return result

    # Web JWT 登录
    @app.post("/v1/admin/auth/login")
    async def admin_auth_login(request: Request) -> dict[str, Any]:
        wa = get_web_auth()
        if not wa or not wa.available or not wa.setup_completed:
            raise HTTPException(status_code=501, detail="JWT auth not configured")
        ckey = _client_key(request)
        now = time.monotonic()
        with _login_lock:
            fails = [t for t in _login_failures.get(ckey, []) if now - t < _LOGIN_WINDOW_SEC]
            if fails:
                _login_failures[ckey] = fails
            else:
                _login_failures.pop(ckey, None)
            if len(fails) >= _LOGIN_MAX_FAILURES:
                raise HTTPException(status_code=429, detail="Too many failed login attempts; try again later")

        body = await request.json()
        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")
        result = await asyncio.to_thread(wa.login, username, password)
        if not result.get("ok"):
            with _login_lock:
                _login_failures.setdefault(ckey, []).append(time.monotonic())
            raise HTTPException(status_code=401, detail=result.get("error", "login failed"))
        with _login_lock:
            _login_failures.pop(ckey, None)
        return result

    # Web JWT 修改密码（需认证）
    @app.post("/v1/admin/auth/change-password")
    async def admin_auth_change_password(request: Request) -> dict[str, Any]:
        auth_kind = verify_admin_token(request)  # Require valid session
        wa = get_web_auth()
        if not wa or not wa.available or not wa.setup_completed:
            raise HTTPException(status_code=501, detail="JWT auth not configured")
        body = await request.json()
        username = str(body.get("username") or "").strip()
        old_password = str(body.get("old_password") or "")
        new_password = str(body.get("new_password") or "")
        if not username or not new_password:
            raise HTTPException(status_code=400, detail="username and new_password required")
        if auth_kind == "jwt":
            jwt_user = str(getattr(request.state, "auth_user", "") or "")
            if jwt_user and jwt_user != username:
                raise HTTPException(status_code=403, detail="Cannot change password for another user")
        try:
            changed = await asyncio.to_thread(
                wa.change_password,
                username,
                new_password,
                old_password=old_password or None,
                require_old=(auth_kind != "machine"),
                rotate_jwt_secret=True,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not changed:
            raise HTTPException(status_code=404, detail="user not found")
        return {"ok": True}

    from starlette.responses import RedirectResponse as _RR

    # [2026-05-16] Web chat frontend
    web_dist = state.workspace_root / "adapters" / "web" / "frontend" / "dist"
    web_mounted = False
    serve_frontend = web_access.serve_frontend(config_store)
    if serve_frontend and web_dist.is_dir():
        # [2026-06-22] 反代 Host 头为 localhost 时，StaticFiles 的 307 /web→/web/
        # 会生成 http://localhost/web/ 导致浏览器跳转错误。
        # 用相对路径重定向绕过，不依赖 Host 头。
        @app.get("/web")
        async def _web_trailing_slash() -> _RR:
            return _RR("./web/")

        web_files = _DesktopWebFiles if state.desktop_url else StaticFiles
        app.mount("/web", web_files(directory=str(web_dist), html=True), name="web")
        web_mounted = True
        print(f"[web] 前端地址: http://{{host}}:{{port}}/web/", flush=True)

    # Legacy admin assets are optional. If adapters/admin is absent, keep /admin
    # as a stable entry point by redirecting it to the current web frontend.
    admin_dir = state.workspace_root / "adapters" / "admin"
    if serve_frontend and admin_dir.is_dir():
        @app.get("/admin")
        async def _admin_trailing_slash() -> _RR:
            return _RR("./admin/")

        app.mount("/admin", StaticFiles(directory=str(admin_dir), html=True), name="admin")
        print(f"[admin] 管理界面地址: http://{{host}}:{{port}}/admin/", flush=True)
    elif web_mounted:
        @app.get("/admin")
        @app.get("/admin/")
        async def _admin_redirect_to_web() -> _RR:
            return _RR("/web/")

    # ── 插件能力清单 + 插件路由挂载 ─────────────────────────────
    # Why: 插件声明自己有什么（hook、工具、路由、前端 manifest），不指定给谁用；
    # web 前端和 Discord adapter 从这里发现能力。How: 聚合 hook_registry 元数据
    # 与 routes face 的声明，PLUGIN_META 的 client 字段原样透传。
    @app.get("/v1/plugins")
    async def list_registered_plugins(response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        routes_by_owner: dict[str, list[dict[str, Any]]] = {}
        routes_face = getattr(state, "routes_face", None)
        if routes_face is not None:
            for rec in routes_face.list_routes():
                routes_by_owner.setdefault(rec["owner"], []).append(rec)
        known: set[str] = set()
        plugins_out: list[dict[str, Any]] = []
        for meta in state.hook_registry.list_plugins():
            name = str(meta.get("name") or "")
            known.add(name)
            plugins_out.append({
                "name": name,
                "version": str(meta.get("version") or ""),
                "description": str(meta.get("description") or ""),
                "author": str(meta.get("author") or ""),
                "module": str(meta.get("module") or ""),
                "hooks": list(meta.get("hooks") or []),
                "tools": list(meta.get("tools") or []),
                "routes": routes_by_owner.get(name, []),
                "web": meta.get("web"),
            })
        # 有路由声明但没有元数据的 owner（加载中途失败等）也列出，便于排查。
        for owner, recs in sorted(routes_by_owner.items()):
            if owner not in known:
                plugins_out.append({
                    "name": owner, "version": "", "description": "",
                    "author": "", "module": "", "hooks": [], "tools": [],
                    "routes": recs, "web": None,
                })
        return {"plugins": plugins_out}

    # 插件路由挂载必须放在 create_app 尾部：核心路由全部先注册，
    # 路由面的冲突检测才能以完整核心集合为基准，插件无法遮蔽核心端点。
    if getattr(state, "routes_face", None) is not None:
        state.routes_face.attach(app, workspace_root=state.workspace_root)

    # 启动时写入/复用共享文件供 engine 与适配器读取（0600 权限，不在 stdout 打印明文）
    init_admin_token(state.workspace_root / "data")

    return app
