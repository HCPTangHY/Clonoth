"""Shell selection, privileged-shell policy and cross-platform process helpers.

Run: TMPDIR=$PWD/data/temp python3.11 -B -m unittest tests.test_cross_platform_shells
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from toolbox import shells  # noqa: E402
from toolbox._common import decode_process_output, kill_process_tree  # noqa: E402


def _reset_shell_caches() -> None:
    shells.available.cache_clear()
    shells.git_bash_path.cache_clear()


class ShellResolutionTests(unittest.TestCase):
    def tearDown(self) -> None:
        _reset_shell_caches()

    def _with(self, names: tuple[str, ...]):
        _reset_shell_caches()
        return patch.object(shells, "available", return_value=names)

    def test_default_is_first_available(self) -> None:
        with self._with(("cmd", "powershell", "gitbash")):
            self.assertEqual(shells.resolve(None).name, "cmd")
            self.assertEqual(shells.resolve("").name, "cmd")

    def test_cmd_and_sh_use_platform_shell_string(self) -> None:
        for names in (("cmd",), ("sh",)):
            with self._with(names):
                shell = shells.resolve(None)
                self.assertEqual(shells.build_launch(shell, "echo hi"), ("shell", "echo hi"))

    def test_powershell_uses_noninteractive_argv(self) -> None:
        with self._with(("cmd", "powershell")), patch.object(shells.shutil, "which", return_value="C:/ps.exe"):
            mode, argv = shells.build_launch(shells.resolve("PowerShell.exe"), "Get-Date")
        self.assertEqual(mode, "exec")
        self.assertEqual(argv, ["C:/ps.exe", "-NoProfile", "-NonInteractive", "-Command", "Get-Date"])

    def test_bash_request_falls_back_to_git_bash_on_windows(self) -> None:
        with self._with(("cmd", "gitbash")), patch.object(shells, "git_bash_path", return_value="C:/Git/bin/bash.exe"):
            shell = shells.resolve("bash")
            self.assertEqual(shell.name, "gitbash")
            self.assertEqual(shells.build_launch(shell, "ls")[1], ["C:/Git/bin/bash.exe", "-c", "ls"])

    def test_unavailable_shell_is_rejected_with_choices(self) -> None:
        with self._with(("sh", "bash")):
            with self.assertRaises(shells.ShellUnavailable) as cm:
                shells.resolve("shizuku")
        self.assertIn("sh, bash", str(cm.exception))

    def test_shizuku_is_privileged_and_uses_rish(self) -> None:
        with self._with(("sh", "shizuku")), patch.object(shells.shutil, "which", return_value="/bin/rish"):
            shell = shells.resolve("rish")
        self.assertEqual(shell.name, "shizuku")
        self.assertTrue(shell.privileged)
        self.assertEqual(shells.build_launch(shell, "ls /sdcard/Android/data")[1],
                         ["/bin/rish", "-c", "ls /sdcard/Android/data"])

    def test_schema_enum_lists_only_available_shells(self) -> None:
        with self._with(("cmd", "gitbash")):
            schema = shells.extend_schema({"type": "object", "properties": {"command": {"type": "string"}}})
        self.assertEqual(schema["properties"]["shell"]["enum"], ["cmd", "gitbash"])
        self.assertIn("Default: cmd", schema["properties"]["shell"]["description"])
        self.assertIn("command", schema["properties"])

    def test_host_detection_has_platform_default(self) -> None:
        _reset_shell_caches()
        names = shells.available()
        self.assertEqual(names[0], "cmd" if os.name == "nt" else "sh")


class PrivilegedShellPolicyTests(unittest.TestCase):
    def test_privileged_shell_overrides_auto_command_default(self) -> None:
        import yaml
        from supervisor.policy import PolicyEngine

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data").mkdir()
            (root / "data" / "policy.yaml").write_text(
                yaml.safe_dump({"execute_command": {"default": "auto", "deny_patterns": [r"\bmkfs\b"]}}),
                encoding="utf-8",
            )
            eng = PolicyEngine(workspace_root=root)
            level = lambda **kw: eng.evaluate(op="execute_command", parameters=kw).safety_level.value  # noqa: E731
            self.assertEqual(level(command="ls"), "auto")
            self.assertEqual(level(command="ls", shell="cmd"), "auto")
            self.assertEqual(level(command="ls", shell="shizuku"), "approval_required")
            self.assertEqual(level(command="ls", shell="RISH"), "approval_required")
            # Hard denials still win over the privileged-shell approval.
            self.assertEqual(level(command="mkfs /dev/x", shell="shizuku"), "deny")


class ExecuteCommandShellTests(unittest.IsolatedAsyncioTestCase):
    def _ctx(self, root: Path):
        return SimpleNamespace(
            workspace_root=root,
            effective_workspace=root,
            request_op=AsyncMock(return_value={"safety_level": "auto"}),
            check_cancelled=AsyncMock(return_value=False),
            wait_for_approval=AsyncMock(return_value={"status": "allowed"}),
        )

    async def test_unavailable_shell_fails_before_approval(self) -> None:
        from toolbox.builtins.execute_command import execute_command

        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(Path(tmp))
            res = await execute_command({"command": "echo hi", "shell": "no-such-shell"}, ctx)
        self.assertFalse(res["ok"])
        self.assertIn("not available", res["error"])
        ctx.request_op.assert_not_awaited()

    async def test_guard_params_match_registry_preflight(self) -> None:
        from toolbox.builtins.execute_command import execute_command

        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(Path(tmp))
            res = await execute_command({"command": "echo hi"}, ctx)
            self.assertTrue(res["ok"], res)
            self.assertEqual(ctx.request_op.await_args.args, ("execute_command", {"command": "echo hi"}))
            self.assertEqual(res["data"]["shell"], shells.platform_default())
            self.assertIn("hi", res["data"]["output"])

            shell_name = shells.available()[-1]
            res = await execute_command({"command": "echo hi", "shell": shell_name}, ctx)
            self.assertTrue(res["ok"], res)
            self.assertEqual(ctx.request_op.await_args.args,
                             ("execute_command", {"command": "echo hi", "shell": shell_name}))

    async def test_commands_do_not_inherit_worker_stdin(self) -> None:
        from toolbox.builtins.execute_command import execute_command

        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(Path(tmp))
            for name in shells.available():
                if name in shells.PRIVILEGED_SHELLS:
                    continue
                with self.subTest(shell=name):
                    python = f'"{Path(sys.executable).as_posix()}"'
                    if name in ('powershell', 'pwsh'):
                        python = '& ' + python
                    command = f'{python} -c "import sys; print(len(sys.stdin.buffer.read(1)))"'
                    mode, _ = shells.build_launch(shells.resolve(name), command)
                    launch = f'create_subprocess_{mode}'
                    # The test runner itself may already have EOF on stdin.
                    with patch.object(asyncio, launch, wraps=getattr(asyncio, launch)) as spawn:
                        res = await execute_command({'command': command, 'shell': name, 'timeout_sec': 10}, ctx)
                    self.assertTrue(res['ok'], res)
                    self.assertEqual(spawn.await_args.kwargs.get('stdin'), asyncio.subprocess.DEVNULL)
                    self.assertEqual(res['data']['returncode'], 0, res)
                    self.assertEqual(res['data']['output'].strip(), '0')

    async def test_timeout_kills_grandchildren(self) -> None:
        from toolbox.builtins.execute_command import execute_command

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker = root / "alive.txt"
            child = (
                "import time, pathlib\n"
                "time.sleep(2)\n"
                f"pathlib.Path({str(marker)!r}).write_text('x')\n"
            )
            (root / "child.py").write_text(child, encoding="utf-8")
            py = f'"{sys.executable}"'
            if os.name == "nt":
                command = f'start /b "" {py} child.py & {py} -c "import time; time.sleep(30)"'
            else:
                command = f"{py} child.py & {py} -c 'import time; time.sleep(30)'"
            started = time.monotonic()
            res = await execute_command({"command": command, "timeout_sec": 0.5}, self._ctx(root))
            self.assertFalse(res["ok"])
            self.assertIn("timeout", res["error"])
            self.assertLess(time.monotonic() - started, 10)
            await asyncio.sleep(2.5)
            self.assertFalse(marker.exists(), "grandchild survived the timeout kill")


class ProcessHelperTests(unittest.TestCase):
    def test_decode_prefers_utf8_then_host_code_page(self) -> None:
        self.assertEqual(decode_process_output("中文".encode("utf-8")), "中文")
        self.assertEqual(decode_process_output(b""), "")
        with patch("toolbox._common._output_encodings", return_value=("utf-8", "gbk")):
            self.assertEqual(decode_process_output("中文".encode("gbk")), "中文")
        with patch("toolbox._common._output_encodings", return_value=("utf-8",)):
            self.assertIn("\ufffd", decode_process_output(b"\xff\xfe\xfa"))

    def test_kill_process_tree_rejects_invalid_pids(self) -> None:
        self.assertFalse(kill_process_tree(0))
        self.assertFalse(kill_process_tree(1))
        self.assertFalse(kill_process_tree("bad"))  # type: ignore[arg-type]
        self.assertFalse(kill_process_tree(os.getpid()))  # own process group is never killed

    def test_windows_never_targets_own_pid(self) -> None:
        import toolbox._common as common

        with patch.object(common, 'os', SimpleNamespace(name='nt', getpid=lambda: 4567)), \
                patch.object(common.subprocess, 'run') as run:
            proc = SimpleNamespace(pid=4567, kill=Mock())
            self.assertFalse(kill_process_tree(proc.pid))
            common.kill_process_group(proc)
            run.assert_not_called()
            proc.kill.assert_not_called()

    def test_kill_process_group_tolerates_missing_posix_apis(self) -> None:
        import toolbox._common as common

        proc = SimpleNamespace(pid=12345, kill=lambda: None)
        with patch.object(common, "kill_process_tree", side_effect=lambda pid: False):
            common.kill_process_group(proc)  # falls back to proc.kill without raising


class MemoryHitLockTests(unittest.TestCase):
    def test_lock_helper_works_on_this_platform(self) -> None:
        from engine.builtin import memory_hits

        with tempfile.TemporaryDirectory() as tmp:
            with (Path(tmp) / ".hit_cache.lock").open("a") as guard:
                memory_hits._lock_exclusive(guard)

    def test_module_imports_without_fcntl(self) -> None:
        import importlib
        import builtins

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "fcntl":
                raise ImportError("no fcntl")
            if name == "msvcrt":
                return SimpleNamespace(LK_LOCK=1, locking=lambda *a: None)
            return real_import(name, *args, **kwargs)

        import engine.builtin.memory_hits as memory_hits

        try:
            with patch("builtins.__import__", side_effect=fake_import):
                reloaded = importlib.reload(memory_hits)
            self.assertIsNone(reloaded._fcntl)
            with tempfile.TemporaryDirectory() as tmp:
                with (Path(tmp) / "x.lock").open("a") as guard:
                    reloaded._lock_exclusive(guard)
        finally:
            importlib.reload(memory_hits)


if __name__ == "__main__":
    unittest.main()
