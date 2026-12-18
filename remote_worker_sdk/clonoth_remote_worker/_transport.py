"""Transport selection. Virtual Clonoth instance addresses must never reach DNS."""
from __future__ import annotations

import inspect
import ipaddress
import logging
import re
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import websockets


class _Connect(websockets.connect):
    # Both the direct Authorization header and the relay upgrade ticket are
    # confidential. Never repeat either on a server-selected redirect target.
    def process_redirect(self, exc):  # websockets asyncio
        return exc

    def handle_redirect(self, uri):  # websockets legacy (12/13)
        raise ConnectionError("Worker WebSocket redirects are not allowed")


# Wire debug logs include handshake headers and the hello_ack device token.
_wire_log = logging.Logger(__name__ + ".wire")
_wire_log.disabled = True
_RELAY = re.compile(r"cln3-([a-z2-7]{51}[aq])\.([a-z0-9.-]+)\.invalid")
_LAN = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")))


def _local(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or any(address in network for network in _LAN)


def target(address: str) -> tuple[str, str | None]:
    """Return a canonical WebSocket base and the instance fingerprint, if relayed."""
    raw = address.strip()
    if not re.fullmatch(r"(?:https?|wss?)://[a-z0-9.\[\]:_-]+(?:/[a-z0-9./_-]*)?", raw, re.I | re.ASCII):
        raise ValueError("Invalid Supervisor address; do not include credentials or parameters")
    url = urlsplit(raw)
    host = url.hostname or ""
    secure = url.scheme in ("https", "wss")
    if not host or url.port == 0 or url.netloc.endswith(":"):
        raise ValueError("Invalid Supervisor host or port")
    port = f":{url.port}" if url.port not in (None, 443 if secure else 80) else ""
    path = url.path.rstrip("/")
    if re.match(r"cln\d+-", host) or host.rstrip(".").endswith(".invalid"):
        match = _RELAY.fullmatch(host)
        if not match or url.scheme != "https" or path or url.port == 443:
            raise ValueError("Invalid Clonoth v3 instance address")
        identity, relay = match.groups()
        if relay in ("localhost", "127.0.0.1"):
            if not port:
                raise ValueError("Local relay requires an explicit port")
            base = "ws://127.0.0.1"
        else:
            if (len(relay) > 253 or "." not in relay or re.search(r"\.(?:localhost|invalid|\d+|0x[0-9a-f]+)$", relay)
                    or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                               for label in relay.split("."))):
                raise ValueError("Invalid Clonoth relay hostname")
            base = "wss://" + relay
        return f"{base}{port}/v3/instance/{identity}", identity
    if not secure and not _local(host):
        raise ValueError("Remote Supervisor requires HTTPS or WSS")
    host = f"[{host}]" if ":" in host else host
    return f"{'wss' if secure else 'ws'}://{host}{port}{path}", None


@asynccontextmanager
async def connect(base: str, identity: str | None, token: str):
    if not token or not token.isascii() or not token.isprintable():
        raise ValueError("Invalid worker credential")
    params = inspect.signature(websockets.connect).parameters
    options = {"proxy": None} if "proxy" in params else {}
    if identity is not None:
        from ._relay import RelaySocket, authenticate

        ticket, channel = await authenticate(base, identity, token)
        options.update(subprotocols=["clonoth.v3", "ticket." + ticket], compression=None, max_size=60016)
        endpoint = base + "/client"
    else:
        headers = {"Authorization": f"Bearer {token}"}
        options["additional_headers" if "additional_headers" in params else "extra_headers"] = headers
        endpoint = base + "/v1/ws/worker"
    async with _Connect(endpoint, **options, logger=_wire_log, ping_interval=15, ping_timeout=20) as wire:
        if identity is None:
            yield wire
        else:
            if wire.subprotocol != "clonoth.v3":
                raise ConnectionError("Expected Clonoth v3 relay protocol")
            yield RelaySocket(wire, channel)
