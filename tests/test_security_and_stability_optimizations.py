from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image
import yaml

import engine.attachments as attachment_module
from engine.attachments import (
    inspect_raster_image_bytes,
    prepare_messages_for_llm,
)
from engine.builtin.attachment import AttachmentCollector
from engine.builtin.error_snapshot import ErrorSnapshotHandler
import engine.data_cleanup as data_cleanup
from engine.inference.pseudo_handlers import _paths_to_attachments_with_missing
from engine.inference.resume_builder import _select_attachments
from clonoth_sdk.config import BotConfig
from clonoth_sdk.event_router import EventRouter
from clonoth_sdk.state import SessionState
from clonoth_sdk.types import Event
from supervisor.eventlog import EventLog, _SUBSCRIBER_QUEUE_MAXSIZE
from supervisor.policy import PolicyEngine
from supervisor.web_auth import WebAuthManager
from toolbox._common import communicate_bounded
from toolbox.registry import ToolRegistry


_TEMP_ROOT = Path(__file__).resolve().parent.parent / "data" / "temp"
_TEMP_ROOT.mkdir(parents=True, exist_ok=True)


def _temp_dir() -> tempfile.TemporaryDirectory[str]:
    return tempfile.TemporaryDirectory(prefix="opt-audit-", dir=_TEMP_ROOT)


def _make_png(size: tuple[int, int] = (8, 8)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, (40, 120, 200, 255)).save(buf, format="PNG")
    return buf.getvalue()


class AttachmentSourceBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = _temp_dir()
        self.base = Path(self._tmp.name)
        self.root = self.base / "install_root"
        self.root.mkdir(parents=True)
        (self.root / "data" / "attachments").mkdir(parents=True)
        (self.root / "data" / "temp").mkdir(parents=True)
        self.png = _make_png()

        # Sensitive & external targets
        (self.root / ".env").write_text("OPENAI_API_KEY=secret", encoding="utf-8")
        (self.root / "data" / "config.yaml").write_text("api_key: secret\n", encoding="utf-8")
        (self.root / "data" / "sessions.json").write_text('{"s1": {}}', encoding="utf-8")
        (self.root / "data" / ".admin_token").write_text("adm-tok", encoding="utf-8")
        self.outside = self.base / "outside_secret.txt"
        self.outside.write_text("outside-secret", encoding="utf-8")

        # Benign workspace files
        (self.root / "docs").mkdir()
        (self.root / "docs" / "guide.txt").write_text("hello guide", encoding="utf-8")
        (self.root / "data" / "temp" / "plot.png").write_bytes(self.png)

    def tearDown(self) -> None:
        with attachment_module._POLICY_ENGINE_CACHE_LOCK:
            attachment_module._POLICY_ENGINE_CACHE.clear()
        self._tmp.cleanup()

    def test_pseudo_paths_block_credentials_escapes_symlinks_and_hardlinks(self) -> None:
        sym_outside = self.root / "docs" / "link_outside.txt"
        sym_outside.symlink_to(self.outside)
        sym_env = self.root / "docs" / "link_env.txt"
        sym_env.symlink_to(self.root / ".env")
        hl_token = self.root / "data" / "attachments" / "hl_token.txt"
        os.link(self.root / "data" / ".admin_token", hl_token)

        blocked = [
            str(self.outside),
            "../outside_secret.txt",
            ".env",
            "data/config.yaml",
            "data/sessions.json",
            "docs/link_outside.txt",
            "docs/link_env.txt",
            "data/attachments/hl_token.txt",
        ]
        atts, missing = _paths_to_attachments_with_missing(
            blocked + ["docs/guide.txt", "data/temp/plot.png"],
            self.root,
            session_id="sess1",
        )
        self.assertEqual(len(atts), 2)
        for att in atts:
            self.assertTrue(att["path"].startswith("data/attachments/"), att)
        self.assertEqual(len(missing), len(blocked))

        # Size limit enforcement
        with patch.object(attachment_module, "_MAX_ATTACHMENT_COPY_BYTES", 4):
            atts_big, missing_big = _paths_to_attachments_with_missing(
                ["docs/guide.txt"], self.root, session_id="sess1",
            )
        self.assertEqual(atts_big, [])
        self.assertEqual(len(missing_big), 1)
        self.assertIn("50MiB", missing_big[0])

    def test_extra_roots_allowed_when_policy_configured(self) -> None:
        shared = self.base / "shared_assets"
        shared.mkdir()
        (shared / "diagram.png").write_bytes(self.png)
        (self.root / "data" / "policy.yaml").write_text(
            yaml.safe_dump({"extra_roots": [str(shared)]}), encoding="utf-8",
        )
        with attachment_module._POLICY_ENGINE_CACHE_LOCK:
            attachment_module._POLICY_ENGINE_CACHE.clear()

        atts, missing = _paths_to_attachments_with_missing(
            [str(shared / "diagram.png")], self.root, session_id="sess1",
        )
        self.assertEqual(missing, [])
        self.assertEqual(len(atts), 1)
        self.assertTrue(atts[0]["path"].startswith("data/attachments/"))

    def test_select_attachments_and_collector_reject_unsafe_sources(self) -> None:
        poisoned_collected = [
            {"path": ".env", "name": ".env", "type": "file"},
            {"path": "data/attachments/../../.env", "name": "escape", "type": "file"},
        ]
        selected = _select_attachments(
            poisoned_collected,
            [".env", "data/attachments/../../.env", "data/sessions.json", str(self.outside), "docs/guide.txt"],
            workspace_root=self.root,
            session_id="sess2",
        )
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0]["name"], "guide.txt")
        self.assertTrue(selected[0]["path"].startswith("data/attachments/"))

        for bad in (str(self.outside), ".env", "data/config.yaml", "data/attachments/../../.env"):
            norm = AttachmentCollector._normalize_attachment(
                {"path": bad}, workspace_root=self.root, session_id="sess2",
            )
            self.assertIsNone(norm, bad)

        good = AttachmentCollector._normalize_attachment(
            {"path": "data/temp/plot.png"}, workspace_root=self.root, session_id="sess2",
        )
        self.assertIsNotNone(good)
        assert good is not None
        self.assertTrue(good["path"].startswith("data/attachments/"))


class EventLogAndRouterReliabilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_cross_thread_append_preserves_monotonic_order_and_bounds_queue(self) -> None:
        with _temp_dir() as tmp:
            evlog = EventLog(Path(tmp) / "events.jsonl", run_id="r1")
            q_sess = evlog.subscribe("s1")
            q_glob = evlog.subscribe_global()
            self.assertEqual(q_sess.maxsize, _SUBSCRIBER_QUEUE_MAXSIZE)

            def _worker(batch: int) -> None:
                for i in range(60):
                    evlog.append(
                        session_id="s1",
                        component="worker",
                        type_="tick",
                        payload={"batch": batch, "i": i},
                    )

            loop = asyncio.get_running_loop()
            with ThreadPoolExecutor(max_workers=4) as pool:
                futs = [loop.run_in_executor(pool, _worker, b) for b in range(4)]
                for j in range(40):
                    evlog.append(session_id="s1", component="loop", type_="tick", payload={"j": j})
                    await asyncio.sleep(0)
                await asyncio.gather(*futs)

            await asyncio.sleep(0.05)
            seqs_sess = []
            while not q_sess.empty():
                seqs_sess.append(q_sess.get_nowait()["seq"])
            seqs_glob = []
            while not q_glob.empty():
                seqs_glob.append(q_glob.get_nowait()["seq"])

            self.assertEqual(len(seqs_sess), 280)
            self.assertEqual(seqs_sess, sorted(seqs_sess))
            self.assertEqual(seqs_sess, list(range(1, 281)))
            self.assertEqual(seqs_glob, seqs_sess)

            # Overflow beyond maxsize drops oldest without raising QueueFull
            for _ in range(_SUBSCRIBER_QUEUE_MAXSIZE + 25):
                evlog.append(session_id="s1", component="flood", type_="spam", payload={})
            await asyncio.sleep(0.05)
            self.assertEqual(q_sess.qsize(), _SUBSCRIBER_QUEUE_MAXSIZE)
            last_item = None
            while not q_sess.empty():
                last_item = q_sess.get_nowait()
            assert last_item is not None
            self.assertEqual(last_item["seq"], evlog.current_seq)

    async def test_event_router_cold_start_cursor_reconnect_catchup_and_backoff_reset(self) -> None:
        state = SessionState()
        cb = SimpleNamespace(**{
            name: AsyncMock()
            for name in (
                "send_reply", "send_to_channel", "send_intermediate_reply",
                "update_progress", "finalize_main_progress",
                "create_child_progress", "update_child_progress", "finalize_child_progress",
                "show_approval_ui", "refresh_typing", "mark_trigger_timeout",
            )
        })
        cfg = BotConfig(base_url="http://127.0.0.1:8765", entry_node_id="main", conversation_key_prefix="dc")

        def _mk_evt(seq: int) -> dict:
            return {
                "schema_version": 1,
                "seq": seq,
                "event_id": f"e-{seq}",
                "ts": "2026-12-12T00:00:00+00:00",
                "run_id": "r1",
                "session_id": "s1",
                "component": "supervisor",
                "type": "custom_test_event",
                "payload": {"n": seq},
            }

        attempt = 0

        class FakeClient:
            def __init__(self) -> None:
                self.poll_calls: list[dict] = []

            async def poll_events(self, *, after_seq: int = 0, types=None, limit=None, tail: bool = False):
                self.poll_calls.append({"after_seq": after_seq, "limit": limit, "tail": tail})
                if tail:
                    return [Event.from_dict(_mk_evt(40))]
                if after_seq == 41:
                    # Missed events 42 and 43 while disconnected
                    return [Event.from_dict(_mk_evt(42)), Event.from_dict(_mk_evt(43))]
                return []

            async def ws_connect(self, last_seq: int = 0, *, on_connected=None):
                nonlocal attempt
                attempt += 1
                if on_connected is not None:
                    await on_connected()
                if attempt == 1:
                    # Pretend connection lived > 30s before dropping
                    router._ws_connected_at = time.monotonic() - 35.0
                    yield _mk_evt(41)
                    raise ConnectionError("simulated network drop after long uptime")
                else:
                    # Server WS also buffered 43 (overlap!) + new live event 44
                    yield _mk_evt(43)
                    yield _mk_evt(44)
                    router.stop()

        client = FakeClient()
        router = EventRouter(client, state, cb, cfg)  # type: ignore[arg-type]
        seen_seqs: list[int] = []

        async def _hook(ev: Event) -> str:
            seen_seqs.append(ev.seq)
            return "handled"

        router.set_raw_event_hook(_hook)
        sleep_delays: list[float] = []

        orig_sleep = asyncio.sleep

        async def _fast_sleep(delay: float):
            if delay >= 1.0:
                sleep_delays.append(delay)
                await orig_sleep(0)
            else:
                await orig_sleep(delay)

        with patch("clonoth_sdk.event_router.asyncio.sleep", side_effect=_fast_sleep):
            await router.run()

        # Cold start aligned at 40 (not replayed); dispatched 41, caught up 42+43, deduplicated WS 43, dispatched 44
        self.assertEqual(seen_seqs, [41, 42, 43, 44])
        self.assertEqual(client.poll_calls[0], {"after_seq": 0, "limit": 1, "tail": True})
        self.assertEqual(client.poll_calls[1]["after_seq"], 41)
        self.assertEqual(sleep_delays, [EventRouter._WS_RETRY_DELAY])

    def test_global_ws_subscribes_before_initial_frame(self) -> None:
        from fastapi.testclient import TestClient
        import supervisor.admin_api as admin_api
        from supervisor.api import create_app
        from supervisor.config_store import ConfigStore
        from supervisor.state import SupervisorState

        prev_token = admin_api._admin_token
        prev_wa = admin_api._web_auth
        try:
            with _temp_dir() as tmp:
                root = Path(tmp)
                (root / "data").mkdir(parents=True, exist_ok=True)
                (root / "data" / ".admin_token").write_text("ws-test-token\n", encoding="utf-8")
                admin_api._admin_token = ""
                admin_api._web_auth = None
                with patch("supervisor.state.auto_discover_and_register", return_value={}), \
                        patch("engine.hooks.loader.load_external_plugins", return_value=0):
                    evlog = EventLog(root / "data" / "events.jsonl", run_id="ws-test")
                    pol = PolicyEngine(workspace_root=root)
                    st = SupervisorState(workspace_root=root, eventlog=evlog, policy=pol)
                    cs = ConfigStore(path=root / "data" / "config.yaml")
                    app = create_app(state=st, process_manager=None, config_store=cs)

                tok = admin_api.get_admin_token()
                with TestClient(app) as tc:
                    with tc.websocket_connect(
                        "/v1/ws",
                        headers={"Authorization": f"Bearer {tok}"},
                    ) as ws:
                        # Append an event BEFORE sending the client's initial {"last_seq": 0} frame
                        emitted = evlog.append(
                            session_id="s-early",
                            component="test",
                            type_="early_event",
                            payload={"ok": True},
                        )
                        ws.send_text('{"last_seq": 0}')
                        received = ws.receive_json()
                        self.assertEqual(received["seq"], emitted["seq"])
                        self.assertEqual(received["type"], "early_event")
        finally:
            admin_api._admin_token = prev_token
            admin_api._web_auth = prev_wa


class PolicyEngineHotReloadTests(unittest.TestCase):
    def test_hot_reload_retains_last_valid_snapshot_on_corrupt_yaml_or_bad_regex(self) -> None:
        with _temp_dir() as tmp:
            root = Path(tmp)
            policy_path = root / "data" / "policy.yaml"
            policy_path.parent.mkdir(parents=True)
            valid_policy = {
                "read_file": {
                    "default": "auto",
                    "rules": [{"pattern": "vault/**", "decision": "deny", "reason": "vault protected"}],
                },
                "execute_command": {
                    "default": "auto",
                    "deny_patterns": [r"\bdrop_prod_db\b"],
                },
            }
            policy_path.write_text(yaml.safe_dump(valid_policy), encoding="utf-8")
            eng = PolicyEngine(workspace_root=root, policy_path=policy_path)
            self.assertEqual(eng.evaluate_read_file(path="vault/key.pem").safety_level.value, "deny")
            self.assertEqual(eng.evaluate_execute_command(command="drop_prod_db now").safety_level.value, "deny")

            # 1) Corrupt YAML syntax on hot reload -> keeps vault & command deny active
            policy_path.write_text("read_file: [unclosed\n", encoding="utf-8")
            os.utime(policy_path, (time.time() + 5, time.time() + 5))
            self.assertEqual(eng.evaluate_read_file(path="vault/key.pem").safety_level.value, "deny")
            self.assertEqual(eng.evaluate_execute_command(command="drop_prod_db now").safety_level.value, "deny")

            # 2) Truncated 0-byte file on hot reload -> keeps last valid snapshot
            policy_path.write_text("", encoding="utf-8")
            os.utime(policy_path, (time.time() + 10, time.time() + 10))
            self.assertEqual(eng.evaluate_read_file(path="vault/key.pem").safety_level.value, "deny")

            # 3) Invalid regex in deny_patterns -> does not raise, keeps last valid snapshot
            bad_regex_policy = {
                "execute_command": {
                    "default": "auto",
                    "deny_patterns": ["[unclosed_regex"],
                },
            }
            policy_path.write_text(yaml.safe_dump(bad_regex_policy), encoding="utf-8")
            os.utime(policy_path, (time.time() + 15, time.time() + 15))
            self.assertEqual(eng.evaluate_execute_command(command="drop_prod_db now").safety_level.value, "deny")
            self.assertEqual(eng.evaluate_read_file(path="vault/key.pem").safety_level.value, "deny")


class SubprocessBoundedReadTests(unittest.IsolatedAsyncioTestCase):
    async def test_communicate_bounded_drains_large_streams_without_deadlock(self) -> None:
        code = (
            "import sys; "
            "sys.stdout.buffer.write(b'A' * 400000); sys.stdout.flush(); "
            "sys.stderr.buffer.write(b'E' * 150000); sys.stderr.flush()"
        )
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", code,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        out_b, err_b, out_trunc, err_trunc = await communicate_bounded(
            proc, max_stdout_bytes=32768, max_stderr_bytes=16384,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(len(out_b), 32768)
        self.assertTrue(out_trunc)
        self.assertEqual(len(err_b), 16384)
        self.assertTrue(err_trunc)

    async def test_script_tool_rejects_truncated_json_over_2mib(self) -> None:
        with _temp_dir() as tmp:
            root = Path(tmp)
            tools_dir = root / "tools"
            tools_dir.mkdir(parents=True)
            (tools_dir / "huge.py").write_text(
                'SPEC = {"name": "huge_tool", "description": "prints huge json", '
                '"input_schema": {"type": "object", "properties": {}}}\n'
                "import sys\n"
                "sys.stdout.write('{\"ok\": true, \"pad\": \"' + ('x' * (2 * 1024 * 1024 + 4096)) + '\"}')\n",
                encoding="utf-8",
            )
            try:
                reg = ToolRegistry(workspace_root=root, tools_dir=tools_dir)
                ctx = SimpleNamespace(workspace_root=root, session_id="s1", task_id="t1", supervisor_url="")
                res = await reg._tool_funcs["huge_tool"]({}, ctx)  # type: ignore[arg-type]
                self.assertFalse(res["ok"])
                self.assertIn("2MiB", res["error"])
            finally:
                while str(root) in sys.path:
                    sys.path.remove(str(root))


class MultimodalImageGuardAndCacheTests(unittest.TestCase):
    def test_pixel_limit_rejects_oversized_dimensions_and_lru_caches_across_calls(self) -> None:
        big_dim_png = _make_png((20, 20))
        with patch.object(attachment_module, "_MAX_IMAGE_PIXELS", 100):
            mime, reason = inspect_raster_image_bytes(big_dim_png)
            self.assertIsNone(mime)
            self.assertIn("exceeds", reason)
            comp_bytes, _ = attachment_module._compress_image_for_llm(big_dim_png, "image/png")
            self.assertEqual(comp_bytes, b"")

        with _temp_dir() as tmp:
            root = Path(tmp)
            rel = "data/attachments/cached.png"
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(_make_png((12, 12)))

            msg = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": f"file://{rel}"}}]}]
            with patch.object(
                attachment_module,
                "_compress_image_for_llm",
                wraps=attachment_module._compress_image_for_llm,
            ) as comp_spy:
                p1 = prepare_messages_for_llm(msg, root)
                p2 = prepare_messages_for_llm(msg, root)
                self.assertEqual(comp_spy.call_count, 1)
                self.assertEqual(
                    p1[0]["content"][0]["image_url"]["url"],
                    p2[0]["content"][0]["image_url"]["url"],
                )

                # Mutating the file invalidates the cache immediately
                target.write_bytes(_make_png((16, 20)))
                os.utime(target, ns=(target.stat().st_atime_ns, target.stat().st_mtime_ns + 1_000_000))
                prepare_messages_for_llm(msg, root)
                self.assertEqual(comp_spy.call_count, 2)


class SnapshotCleanupAndWebAuthTests(unittest.IsolatedAsyncioTestCase):
    async def test_error_snapshot_redacts_base64_and_cleanup_purges_14d(self) -> None:
        self.assertEqual(data_cleanup.ERROR_SNAPSHOT_MAX_AGE, 14 * 24 * 3600)
        with _temp_dir() as tmp:
            root = Path(tmp)
            b64_blob = "A" * 2048
            messages = [{
                "role": "user",
                "content": [{
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{b64_blob}"},
                }],
            }]
            fake_payload = {
                "anthropic_block": {"type": "base64", "media_type": "image/jpeg", "data": b64_blob},
                "gemini_part": {"inlineData": {"mimeType": "image/jpeg", "data": b64_blob}},
            }
            provider = SimpleNamespace(
                model="test-model",
                build_payload=lambda *_a, **_kw: fake_payload,
            )
            ctx = SimpleNamespace(
                response=SimpleNamespace(ok=False, status_code=400, error="bad request"),
                rctx=SimpleNamespace(workspace_root=root, session_id="sess123456", task_id="task1"),
                node=SimpleNamespace(id="coder", tool_mode="native"),
                step=1,
                messages=messages,
                tools=[],
                provider=provider,
                extra={},
            )
            handler = ErrorSnapshotHandler()
            await handler.handle(ctx)

            snap_dir = root / "data" / "llm_error_snapshots"
            files = list(snap_dir.glob("*.json"))
            self.assertEqual(len(files), 1)
            saved_text = files[0].read_text(encoding="utf-8")
            self.assertNotIn(b64_blob, saved_text)
            saved = json.loads(saved_text)
            self.assertIn("<redacted:2048_chars>", saved["messages"][0]["content"][0]["image_url"]["url"])
            self.assertEqual(saved["converted_payload"]["anthropic_block"]["data"], "<redacted_base64:2048_chars>")
            self.assertEqual(saved["converted_payload"]["gemini_part"]["inlineData"]["data"], "<redacted_base64:2048_chars>")

            # Expired snapshot cleanup (>14d deleted, fresh retained)
            old_snap = snap_dir / "20260101_000000_old_s0.json"
            old_snap.write_text("{}", encoding="utf-8")
            old_ts = time.time() - (15 * 24 * 3600)
            os.utime(old_snap, (old_ts, old_ts))
            data_cleanup.purge_dir(snap_dir, data_cleanup.ERROR_SNAPSHOT_MAX_AGE, "llm_error_snapshots")
            self.assertFalse(old_snap.exists())
            self.assertTrue(files[0].exists())

    async def test_web_auth_concurrent_setup_login_and_password_rotation(self) -> None:
        with _temp_dir() as tmp:
            wa = WebAuthManager(Path(tmp))
            if not wa.available:
                self.skipTest("bcrypt/PyJWT not installed")

            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(
                    lambda idx: wa.setup(f"admin{idx}", "strongpass123"),
                    range(6),
                ))
            winners = [r for r in results if r.get("ok")]
            losers = [r for r in results if not r.get("ok")]
            self.assertEqual(len(winners), 1)
            self.assertEqual(len(losers), 5)
            self.assertTrue(all(r.get("error") == "already configured" for r in losers))

            payload = wa.verify_jwt(winners[0]["token"])
            assert payload is not None
            winner_user = payload["sub"]

            login_res = await asyncio.to_thread(wa.login, winner_user, "strongpass123")
            self.assertTrue(login_res["ok"])

            changed = await asyncio.to_thread(
                wa.change_password,
                winner_user,
                "newstrongpass456",
                old_password="strongpass123",
                require_old=True,
                rotate_jwt_secret=True,
            )
            self.assertTrue(changed)
            # Old JWT invalidated after secret rotation, new password works
            self.assertIsNone(wa.verify_jwt(login_res["token"]))
            self.assertFalse((await asyncio.to_thread(wa.login, winner_user, "strongpass123"))["ok"])
            self.assertTrue((await asyncio.to_thread(wa.login, winner_user, "newstrongpass456"))["ok"])

            # Corrupt web_auth.json fails CLOSED (setup remains locked)
            (Path(tmp) / "web_auth.json").write_text("{corrupt-json", encoding="utf-8")
            wa_corrupt = WebAuthManager(Path(tmp))
            self.assertTrue(wa_corrupt.setup_completed)
            self.assertEqual(wa_corrupt.setup("attacker", "strongpass999")["error"], "already configured")

    async def test_event_router_cold_start_failure_does_not_arm_zero_seq_replay(self) -> None:
        poll_calls: list[dict[str, Any]] = []

        class FlakyClient:
            async def poll_events(self, **kw: Any) -> list[Any]:
                poll_calls.append(kw)
                if len(poll_calls) == 1:
                    raise RuntimeError("transient 502 on cold start")
                return [SimpleNamespace(seq=50)]

        router = EventRouter(
            client=FlakyClient(),  # type: ignore[arg-type]
            state=SimpleNamespace(triggers={}),  # type: ignore[arg-type]
            callbacks=SimpleNamespace(),  # type: ignore[arg-type]
            config=SimpleNamespace(entry_node_id="main"),  # type: ignore[arg-type]
        )
        await router._on_ws_connected()
        self.assertFalse(router._seq_initialized)
        self.assertEqual(router._after_seq, 0)
        # Reconnect retries cold-start tail sync instead of replaying after_seq=0
        await router._on_ws_connected()
        self.assertTrue(router._seq_initialized)
        self.assertEqual(router._after_seq, 50)
        self.assertEqual(poll_calls[1], {"after_seq": 0, "limit": 1, "tail": True})


if __name__ == "__main__":
    unittest.main()
