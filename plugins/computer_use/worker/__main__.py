"""Device process entry point shared by Desktop and standalone deployments."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import sys
from pathlib import Path
from urllib.parse import urlsplit

from remote_worker_sdk.clonoth_remote_worker import ControlRejected, RemoteWorker
from .tools import TOOLS, displays, execute


def create_worker(url, token, worker_id, name, consent, screens) -> RemoteWorker:
    worker = RemoteWorker(worker_id=worker_id, worker_name=name, namespace="computer", token=token,
                          capabilities={"displays": screens, "control_version": 1})
    grant = {}

    def clear():
        grant.clear()
        consent.clear()

    async def prompt(payload):
        clear()
        if payload.get("revoke"):
            return True
        mode, sid = payload["mode"], payload["session_id"]
        config = payload.get("config", {})
        monitor = config.get("monitor", 0)
        if mode not in ("observe", "control") or not sid or not payload["scope"]:
            return False
        if monitor and not any(d["id"] == monitor for d in screens):
            raise ControlRejected("monitor_unavailable")
        origin = f"{url}  ·  {name}  ·  显示器 {monitor or '主屏'}"
        if not await consent.request(sid, mode, origin):
            raise ControlRejected(consent.last_error)
        grant.update(scope=payload["scope"], session_id=sid, mode=mode, config=config)
        return True

    def authorize(tool, context):
        return bool(grant and grant["scope"] == context.get("scope")
                    and grant["session_id"] == context.get("session_id")
                    and (grant["mode"] == "control" or TOOLS[tool]["read_only"]))

    worker.on_control = prompt
    worker.on_disconnect = clear
    worker.authorize = authorize
    for key, spec in TOOLS.items():
        @worker.tool(key, spec["description"], spec["input_schema"], timeout_sec=spec["timeout_sec"],
                     stateful=spec["stateful"])
        async def run(args, tool=key):
            return await execute(tool, args, grant["config"])
    return worker


def main():
    from .consent import DeviceConsent

    managed = sys.argv[1:] == ["--managed"]
    host = platform.node()
    if managed:
        # A private one-shot pipe keeps the ephemeral credential off disk and argv.
        options = json.loads(sys.stdin.buffer.readline())
        url, worker_id, token = options["url"], options["id"], options["token"]
        name = host or "本机"
    else:
        env = Path(__file__).resolve().parents[3] / "remote_worker_sdk" / ".env"
        if env.is_file():
            for line in env.read_text(encoding="utf-8").splitlines():
                key, sep, value = line.strip().partition("=")
                if sep and key.strip() in {"CLONOTH_SUPERVISOR_URL", "CLONOTH_WORKER_TOKEN",
                                         "CLONOTH_WORKER_ID", "CLONOTH_WORKER_NAME", "LOG_LEVEL"}:
                    os.environ.setdefault(key.strip(), value.strip().strip("\"'"))
        url = os.getenv("CLONOTH_SUPERVISOR_URL", "http://127.0.0.1:8765")
        token = os.environ.pop("CLONOTH_WORKER_TOKEN", "")
        worker_id = os.getenv("CLONOTH_WORKER_ID", f"cu-{host}")
        name = os.getenv("CLONOTH_WORKER_NAME", f"Computer Use ({host})")
    parsed = urlsplit(url)
    if not token or not parsed.hostname or parsed.username or parsed.query or parsed.fragment:
        raise SystemExit("请设置有效的 CLONOTH_WORKER_TOKEN 和 CLONOTH_SUPERVISOR_URL。")
    if parsed.scheme not in {"https", "wss"} and not (
            parsed.scheme in {"http", "ws"} and parsed.hostname in {"localhost", "127.0.0.1", "::1"}):
        raise SystemExit("远程连接需要 HTTPS 或 WSS。")
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    # Emergency stop is independent of a blocked GUI call or event loop.
    consent = DeviceConsent(lambda: os._exit(0))
    try:
        worker = create_worker(url, token, worker_id, name, consent, displays())
        asyncio.run(worker.run(url))
    except KeyboardInterrupt:
        pass
    finally:
        consent.close()


if __name__ == "__main__":
    main()
