"""Regression checks for zero-config deployment bootstrap and fail-fast diagnostics."""
from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TEMP_BASE = ROOT / "data" / "temp"


class DeployBootstrapTests(unittest.TestCase):
    def setUp(self) -> None:
        TEMP_BASE.mkdir(parents=True, exist_ok=True)
        self._tmp = tempfile.TemporaryDirectory(dir=TEMP_BASE)
        self.ws = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_init_admin_token_generates_reuses_and_honors_env_override(self) -> None:
        import supervisor.admin_api as admin_api

        prev_tok = admin_api._admin_token
        data_dir = self.ws / "data"
        try:
            with patch.dict(os.environ, {"CLONOTH_ADMIN_TOKEN": ""}, clear=False):
                admin_api._admin_token = ""
                first = admin_api.init_admin_token(data_dir)
                self.assertTrue(first)
                tok_file = data_dir / ".admin_token"
                self.assertEqual(tok_file.read_text(encoding="utf-8"), first)
                self.assertEqual(stat.S_IMODE(tok_file.stat().st_mode), 0o600)

                # Simulated supervisor restart without CLONOTH_ADMIN_TOKEN reuses persisted token
                admin_api._admin_token = ""
                second = admin_api.init_admin_token(data_dir)
                self.assertEqual(second, first)

            # Explicit CLONOTH_ADMIN_TOKEN overrides file and persists updated token
            with patch.dict(os.environ, {"CLONOTH_ADMIN_TOKEN": "pinned-env-token"}, clear=False):
                admin_api._admin_token = ""
                third = admin_api.init_admin_token(data_dir)
                self.assertEqual(third, "pinned-env-token")
                self.assertEqual(tok_file.read_text(encoding="utf-8"), "pinned-env-token")
            # Symlinked .admin_token is ignored and atomically replaced with a 0600 regular file
            secret_target = self.ws / "outside_secret.txt"
            secret_target.write_text("should-not-adopt\n", encoding="utf-8")
            tok_file.unlink()
            tok_file.symlink_to(secret_target)
            with patch.dict(os.environ, {"CLONOTH_ADMIN_TOKEN": ""}, clear=False):
                admin_api._admin_token = ""
                fourth = admin_api.init_admin_token(data_dir)
                self.assertNotEqual(fourth, "should-not-adopt")
                self.assertFalse(tok_file.is_symlink())
                self.assertEqual(stat.S_IMODE(tok_file.stat().st_mode), 0o600)
                self.assertEqual(secret_target.read_text(encoding="utf-8"), "should-not-adopt\n")
        finally:
            admin_api._admin_token = prev_tok

    def test_default_data_configs_preserves_hardened_policy_and_policy_example_matches(self) -> None:
        import shutil
        from supervisor.main import _ensure_default_data_configs
        from supervisor.policy import PolicyEngine

        (self.ws / "config.example.yaml").write_text("provider: openai\n", encoding="utf-8")
        (self.ws / "policy.example.yaml").write_text("read_file:\n  default: auto\n  rules: []\n", encoding="utf-8")
        data_dir = self.ws / "data"

        _ensure_default_data_configs(self.ws, data_dir, lambda _msg: None)
        self.assertEqual((data_dir / "config.yaml").read_text(encoding="utf-8"), "provider: openai\n")
        self.assertFalse((data_dir / "policy.yaml").exists())

        pol = PolicyEngine(workspace_root=self.ws)
        self.assertTrue((data_dir / "policy.yaml").is_file())
        self.assertEqual(pol.evaluate_read_file(path="data/.admin_token").safety_level.value, "approval_required")
        self.assertEqual(pol.evaluate_read_file(path="data/config.yaml").safety_level.value, "approval_required")
        self.assertEqual(pol.evaluate_write_file(path="plugins/demo.py").safety_level.value, "approval_required")

        # Repo policy.example.yaml also preserves hardened rules when manually copied
        shutil.copyfile(ROOT / "policy.example.yaml", data_dir / "policy.yaml")
        pol_from_example = PolicyEngine(workspace_root=self.ws)
        for p in ("data/.admin_token", "data/web_auth.json", "data/config.yaml", ".env.local"):
            self.assertEqual(pol_from_example.evaluate_read_file(path=p).safety_level.value, "approval_required", p)
        self.assertEqual(pol_from_example.evaluate_write_file(path="plugins/demo.py").safety_level.value, "approval_required")

        (data_dir / "config.yaml").write_text("provider: deepseek\n", encoding="utf-8")
        _ensure_default_data_configs(self.ws, data_dir, lambda _msg: None)
        self.assertEqual((data_dir / "config.yaml").read_text(encoding="utf-8"), "provider: deepseek\n")

    def test_inbound_rejects_retired_provider_with_422_and_no_orphan_event(self) -> None:
        import supervisor.admin_api as admin_api
        from supervisor.api import create_app
        from supervisor.config_store import ConfigStore
        from supervisor.eventlog import EventLog
        from supervisor.policy import PolicyEngine
        from supervisor.state import SupervisorState

        prev_tok = admin_api._admin_token
        prev_wa = admin_api._web_auth
        try:
            (self.ws / "data").mkdir(parents=True, exist_ok=True)
            (self.ws / "config" / "nodes").mkdir(parents=True, exist_ok=True)
            (self.ws / "config" / "nodes" / "bad_gemini.yaml").write_text(
                "kind: node\ntype: ai\nprovider: gemini\nmodel: gemini-2.5-pro\nprompt: hi\n",
                encoding="utf-8",
            )
            (self.ws / "config" / "nodes" / "good_openai.yaml").write_text(
                "kind: node\ntype: ai\nprovider: openai\nmodel: gpt-4o-mini\nprompt: ok\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"CLONOTH_ADMIN_TOKEN": "inbound-tok"}, clear=False):
                admin_api._admin_token = ""
                admin_api._web_auth = None
                evlog = EventLog(self.ws / "data" / "events.jsonl", "inbound-test")
                st = SupervisorState(
                    workspace_root=self.ws,
                    eventlog=evlog,
                    policy=PolicyEngine(workspace_root=self.ws),
                )
                cs = ConfigStore(path=self.ws / "data" / "config.yaml")
                app = create_app(state=st, process_manager=None, config_store=cs)
                client = TestClient(app)
                hdr = {"Authorization": "Bearer inbound-tok"}

                r = client.post(
                    "/v1/inbound",
                    headers=hdr,
                    json={
                        "channel": "web",
                        "conversation_key": "web:test-bad-provider",
                        "text": "hello",
                        "entry_node_id": "bad_gemini",
                    },
                )
                self.assertEqual(r.status_code, 422, r.text)
                self.assertIn("Unknown provider 'gemini'", r.json()["detail"])
                events = [
                    json.loads(line)
                    for line in (self.ws / "data" / "events.jsonl").read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                self.assertEqual([e for e in events if e.get("type") == "inbound_message"], [])

                # Dispatch inbound targeting good_openai is NOT blocked by a stale session override
                sess_id = st.get_or_create_session(channel="web", conversation_key="web:test-bad-provider")
                st.session_entry_overrides[sess_id] = "bad_gemini"
                r_ok = client.post(
                    "/v1/inbound",
                    headers=hdr,
                    json={
                        "session_id": sess_id,
                        "channel": "web",
                        "conversation_key": "web:test-bad-provider",
                        "text": "child task",
                        "entry_node_id": "good_openai",
                        "dispatch_origin": {"parent_session_id": sess_id},
                    },
                )
                self.assertEqual(r_ok.status_code, 200, r_ok.text)
        finally:
            admin_api._admin_token = prev_tok
            admin_api._web_auth = prev_wa

    def test_preflight_check_nodes_and_process_manager_token_env(self) -> None:
        from supervisor.main import _preflight_check_nodes
        from supervisor.process_manager import ProcessManager

        (self.ws / "config" / "nodes").mkdir(parents=True, exist_ok=True)
        (self.ws / "config" / "nodes" / "legacy.yaml").write_text(
            "kind: node\ntype: ai\nprovider: gemini\nmodel: gemini-2.5-pro\nprompt: test\n",
            encoding="utf-8",
        )
        (self.ws / "config" / "nodes" / "good.local.yaml").write_text(
            "kind: node\ntype: ai\nprovider: openai\nmodel: gpt-4o-mini\nprompt: local override\n",
            encoding="utf-8",
        )
        logs: list[str] = []
        _preflight_check_nodes(self.ws, logs.append)
        self.assertEqual(len(logs), 1)
        self.assertIn("legacy.yaml", logs[0])
        self.assertIn("Unknown provider 'gemini'", logs[0])

        pm = ProcessManager(
            supervisor_url="http://127.0.0.1:8765",
            workspace_root=self.ws,
            log_dir=self.ws / "data" / "logs",
            admin_token="pm-injected-token",
        )
        captured_env: dict[str, str] = {}

        def fake_popen(_cmd, **kwargs):
            captured_env.update(kwargs.get("env") or {})
            m = unittest.mock.MagicMock()
            m.pid = 12345
            return m

        with patch.dict(os.environ, {"CLONOTH_ADMIN_TOKEN": ""}, clear=False), \
                patch("supervisor.process_manager.subprocess.Popen", side_effect=fake_popen):
            pm.start_engine()
        self.assertEqual(captured_env.get("CLONOTH_ADMIN_TOKEN"), "pm-injected-token")


class EngineRegistrationAuthRetryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        TEMP_BASE.mkdir(parents=True, exist_ok=True)
        self._tmp = tempfile.TemporaryDirectory(dir=TEMP_BASE)
        self.ws = Path(self._tmp.name)
        (self.ws / "data").mkdir(parents=True, exist_ok=True)

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    async def test_worker_refreshes_shared_token_after_wait_supervisor_and_fails_fast_on_bad_token(self) -> None:
        from engine import runner, runtime_metrics

        seen_auth: list[str] = []

        def handler(req: httpx.Request) -> httpx.Response:
            path = req.url.path
            auth = req.headers.get("Authorization", "")
            if path == "/v1/engine/register":
                seen_auth.append(auth)
                if auth == "Bearer late-written-token":
                    return httpx.Response(200, json={"ok": True, "orphans_cancelled": 0})
                return httpx.Response(401, json={"detail": "Unauthorized"})
            if path == "/v1/tasks/next":
                raise asyncio.CancelledError
            return httpx.Response(200, json={"ok": True, "async_ids": [], "task_ids": [], "seq": 0})

        async def write_token_on_ready(_http: httpx.AsyncClient, _url: str) -> None:
            (self.ws / "data" / ".admin_token").write_text("late-written-token\n", encoding="utf-8")

        real_client = httpx.AsyncClient
        registry = unittest.mock.MagicMock(load_remote_tools=AsyncMock(return_value=0))
        with patch.dict(os.environ, {"CLONOTH_ADMIN_TOKEN": ""}, clear=False), \
                patch.object(runner, "ToolRegistry", return_value=registry), \
                patch.object(runner, "wait_supervisor", side_effect=write_token_on_ready), \
                patch.object(
                    runner.httpx,
                    "AsyncClient",
                    side_effect=lambda **kw: real_client(
                        transport=httpx.MockTransport(handler),
                        headers=kw.get("headers"),
                        timeout=kw.get("timeout"),
                    ),
                ), \
                patch.object(runtime_metrics, "WorkerMetrics"):
            await runner.worker_loop(supervisor_url="http://sup.local", workspace_root=self.ws, worker_id="w-late")

        self.assertEqual(seen_auth, ["Bearer late-written-token"])

        # Persistent wrong token raises RuntimeError instead of silently polling forever
        (self.ws / "data" / ".admin_token").write_text("wrong-token\n", encoding="utf-8")
        with patch.dict(os.environ, {"CLONOTH_ADMIN_TOKEN": "wrong-env-token"}, clear=False), \
                patch.object(runner, "ToolRegistry", return_value=registry), \
                patch.object(runner, "wait_supervisor", AsyncMock()), \
                patch.object(
                    runner.httpx,
                    "AsyncClient",
                    side_effect=lambda **kw: real_client(
                        transport=httpx.MockTransport(handler),
                        headers=kw.get("headers"),
                        timeout=kw.get("timeout"),
                    ),
                ), \
                patch.object(runtime_metrics, "WorkerMetrics"):
            with self.assertRaises(RuntimeError) as ctx:
                await runner.worker_loop(supervisor_url="http://sup.local", workspace_root=self.ws, worker_id="w-bad")
            self.assertIn("unauthorized", str(ctx.exception).lower())


if __name__ == "__main__":
    unittest.main()
