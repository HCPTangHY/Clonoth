"""Startup policy for the bundled Web UI and independent browser clients."""
from __future__ import annotations

import logging
import os
from urllib.parse import urlsplit

from starlette.requests import HTTPConnection

from .config_store import ConfigStore

logger = logging.getLogger(__name__)


def _settings(store: ConfigStore | None) -> dict:
    # ConfigStore preserves optional, non-provider sections in its YAML snapshot.
    web = store._extra_keys.get("web") if store is not None else None
    return web if isinstance(web, dict) else {}


def serve_frontend(store: ConfigStore | None) -> bool:
    return _settings(store).get("serve_frontend", True) is not False


def _origin(value: str) -> str:
    """Normalize configuration to the scheme/host/port sent by browsers."""
    value = value.strip()
    if not value.isascii() or not value.isprintable() or any(c in value for c in "*\\@?# "):
        raise ValueError
    url = urlsplit(value)
    if url.scheme not in {"http", "https"} or not url.hostname or url.path not in {"", "/"}:
        raise ValueError
    host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
    if url.netloc.lower() not in {host, f"{host}:{url.port}"}:
        raise ValueError
    if url.port is not None and url.port != (443 if url.scheme == "https" else 80):
        host += f":{url.port}"
    return f"{url.scheme}://{host}"


def allowed_origins(store: ConfigStore | None) -> frozenset[str]:
    override = os.getenv("CLONOTH_WEB_ALLOWED_ORIGINS")
    values = override.split(",") if override is not None else _settings(store).get("allowed_origins", [])
    if not isinstance(values, list):
        logger.warning("web.allowed_origins must be a list. External browser access is disabled.")
        return frozenset()
    origins = set()
    for value in values:
        if isinstance(value, str) and not value.strip():
            continue
        try:
            if not isinstance(value, str):
                raise ValueError
            origins.add(_origin(value))
        except ValueError:
            logger.warning("Ignoring invalid web.allowed_origins entry. Expected an exact HTTP(S) origin.")
    return frozenset(origins)


def permits_origin(connection: HTTPConnection, allowed: frozenset[str]) -> bool:
    origins = connection.headers.getlist("origin")
    if not origins:
        return True  # Native clients still authenticate with their own credentials.
    if len(origins) != 1:
        return False
    # Uvicorn applies X-Forwarded-Proto only for trusted proxies. Use the public
    # Host preserved by the proxy, never an arbitrary X-Forwarded-Host header.
    scheme = connection.scope["scheme"]
    scheme = {"ws": "http", "wss": "https"}.get(scheme, scheme)
    if origins[0] in allowed:
        return True
    host = connection.headers.get("host", "")
    try:
        return origins[0] == _origin(f"{scheme}://{host}")
    except ValueError:
        return False
