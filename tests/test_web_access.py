"""Cross-origin and headless behavior of the real Supervisor ASGI application."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from supervisor import admin_api, web_access
from supervisor.api import create_app
from supervisor.config_store import ConfigStore
from supervisor.eventlog import EventLog
from supervisor.policy import PolicyEngine
from supervisor.state import SupervisorState

ORIGIN = "https://client.pages.dev"
TOKEN = "web-access-test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class WebAccessTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for target in ("adapters/web/frontend/dist", "adapters/admin"):
            folder = self.root / target
            folder.mkdir(parents=True)
            (folder / "index.html").write_text("web client", encoding="utf-8")
        for context in (patch.dict(os.environ), patch.object(admin_api, "_admin_token", TOKEN),
                        patch.object(admin_api, "_web_auth", None)):
            context.start()
            self.addCleanup(context.stop)
        os.environ.pop("CLONOTH_WEB_ALLOWED_ORIGINS", None)

    def client(self, web: str = "", *, desktop: bool = False) -> TestClient:
        config = self.root / "data/config.yaml"
        config.parent.mkdir(exist_ok=True)
        config.write_text(web, encoding="utf-8")
        state = SupervisorState(
            workspace_root=self.root,
            desktop_url="http://127.0.0.1:8765" if desktop else None,
            eventlog=EventLog(self.root / "data/events.jsonl", "web-access"),
            policy=PolicyEngine(workspace_root=self.root),
        )
        app = create_app(state=state, process_manager=None, config_store=ConfigStore(path=config))
        return TestClient(app)

    def test_http_preflight_and_auth_are_independent(self) -> None:
        with self.client(f"web:\n  allowed_origins: [{ORIGIN}, http://tauri.localhost, https://tauri.localhost]") as client:
            for origin in (ORIGIN, "http://tauri.localhost", "https://tauri.localhost"):
                headers = {"Origin": origin}
                preflight = client.options("/v1/inbound", headers={
                    **headers, "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "authorization,content-type",
                })
                self.assertEqual(preflight.status_code, 200)
                self.assertEqual(preflight.headers["access-control-allow-origin"], origin)
                self.assertNotIn("access-control-allow-credentials", preflight.headers)
                denied = client.get("/v1/config", headers=headers)
                self.assertEqual(denied.status_code, 401)
                self.assertEqual(denied.headers["access-control-allow-origin"], origin)
                panel = "/v1/plugins/knowledge_inject/web/index.html"
                self.assertEqual(client.get(panel, headers=headers).status_code, 401)
                authorized = client.get(panel, headers={**headers, **AUTH})
                self.assertEqual(authorized.status_code, 200)
                self.assertEqual(authorized.headers["access-control-allow-origin"], origin)
                issue = client.post("/v1/admin/auth/panel-session", headers={**headers, **AUTH},
                                    json={"entry": panel})
                self.assertEqual(issue.status_code, 403)

    def test_rejects_foreign_origins_including_simple_posts(self) -> None:
        with self.client(f"web:\n  allowed_origins: [{ORIGIN}]") as client:
            for foreign in ("null", ORIGIN + ":8181", ORIGIN + ".invalid", "http://client.pages.dev"):
                headers = {"Origin": foreign, "X-Forwarded-Host": foreign.split("//")[-1]}
                preflight = client.options("/v1/config", headers={
                    **headers, "Access-Control-Request-Method": "GET",
                })
                self.assertEqual(preflight.status_code, 400)
                self.assertNotIn("access-control-allow-origin", preflight.headers)
                self.assertEqual(client.get("/v1/config", headers={**AUTH, **headers}).status_code, 403)
                self.assertEqual(client.post("/v1/admin/auth/setup", headers=headers).status_code, 403)

    def test_ws_policy_precedes_accept_and_preserves_native_clients(self) -> None:
        with self.client(f"web:\n  allowed_origins: [{ORIGIN}, http://tauri.localhost]") as client:
            for path in ("/v1/ws", "/v1/sessions/example/ws", "/v1/ws/worker"):
                with self.assertRaises(WebSocketDisconnect):
                    with client.websocket_connect(path, headers={**AUTH, "Origin": "null"}):
                        self.fail("Unauthorized WebSocket was accepted")
            with self.assertRaises(WebSocketDisconnect):
                with client.websocket_connect("/v1/ws/worker", headers={"Origin": ORIGIN}):
                    self.fail("Browser opened the worker channel")
            for headers in (AUTH, {"Origin": ORIGIN}, {"Origin": "http://tauri.localhost"}, {"Origin": "http://testserver"}):
                with client.websocket_connect("/v1/ws", headers=headers) as ws:
                    if "Authorization" not in headers:
                        ws.send_json({"type": "auth", "token": TOKEN})
                    ws.send_json({"notification_sync": True})
                    self.assertEqual(ws.receive_json()["type"], "notification_ready")
            with client.websocket_connect("/v1/ws/worker") as ws:
                ws.send_json({"type": "hello"})
                self.assertFalse(ws.receive_json()["accepted"])

    def test_trusted_proxy_preserves_https_and_wss(self) -> None:
        client = self.client()
        headers = {"Origin": "https://api.example.org", "Host": "api.example.org:443",
                   "X-Forwarded-Proto": "https"}
        self.assertEqual(client.get("/v1/health", headers=headers).status_code, 403)
        proxy = ProxyHeadersMiddleware(client.app, trusted_hosts=["testclient"])
        with TestClient(proxy) as proxied:
            self.assertEqual(proxied.get("/v1/health", headers=headers).status_code, 200)
            with proxied.websocket_connect("/v1/ws", headers={**headers, **AUTH}) as ws:
                ws.send_json({"notification_sync": True})
                self.assertEqual(ws.receive_json()["type"], "notification_ready")
        client.close()

    def test_desktop_web_cache_policy(self) -> None:
        dist = self.root / "adapters/web/frontend/dist"
        (dist / "assets").mkdir()
        for name in ("assets/index-test.js", "assets/index-test.css", "logo.png", "font.woff2"):
            (dist / name).write_bytes(b"asset")
        for desktop in (False, True):
            with self.subTest(desktop=desktop), self.client(desktop=desktop) as client:
                for path in ("/web/", "/web/index.html", "/web/assets/index-test.js", "/web/assets/index-test.css"):
                    response = client.get(path)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.headers.get("cache-control"), "no-store" if desktop else None)
                    conditional = client.get(path, headers={"If-None-Match": response.headers["etag"]})
                    self.assertEqual(conditional.status_code, 200 if desktop else 304)
                for path in ("/web/logo.png", "/web/font.woff2", "/admin/"):
                    first = client.get(path)
                    self.assertNotIn("cache-control", first.headers)
                    self.assertEqual(client.get(path, headers={"If-None-Match": first.headers["etag"]}).status_code, 304)
                manifest = client.get("/v1/plugins", headers=AUTH)
                self.assertEqual(manifest.status_code, 200)
                self.assertEqual(manifest.headers["cache-control"], "no-store")

    def test_default_and_headless(self) -> None:
        with self.client() as client:
            self.assertEqual(client.get("/web/").text, "web client")
            self.assertEqual(client.get("/v1/health", headers={"Origin": ORIGIN}).status_code, 403)
            self.assertEqual(client.get("/v1/health", headers={"Origin": "http://testserver"}).status_code, 200)
        with self.client("web:\n  serve_frontend: false") as client:
            for path in ("/web", "/web/", "/admin/"):
                self.assertEqual(client.get(path, follow_redirects=False).status_code, 404)
            self.assertEqual(client.get("/v1/health").status_code, 200)

    def test_origin_override_is_exact_and_fails_closed(self) -> None:
        os.environ["CLONOTH_WEB_ALLOWED_ORIGINS"] = (
            "https://Client.Pages.Dev:443/, http://[::1]:3210,*,null,https://bad/path,"
            "https://*.example.org, https://user@host, https://bad:65536, https://bad?x=1"
        )
        self.assertEqual(web_access.allowed_origins(None), {ORIGIN, "http://[::1]:3210"})
        os.environ["CLONOTH_WEB_ALLOWED_ORIGINS"] = ""
        self.assertFalse(web_access.allowed_origins(None))


if __name__ == "__main__":
    unittest.main()
