"""Portable tests for the desktop listener and the Windows worker control pipe."""
import asyncio
import socket
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from supervisor import desktop
from supervisor.process_manager import ManagedProcess, ProcessManager


def test_portable_runtime_is_seeded_only_once(tmp_path):
    from supervisor.main import _ensure_default_data_configs

    config = tmp_path / 'config'
    config.mkdir()
    template = config / 'runtime.example.yaml'
    runtime = config / 'runtime.yaml'
    template.write_text('engine:\n  max_steps: 64\n')
    _ensure_default_data_configs(tmp_path, tmp_path / 'data', Mock())
    assert runtime.read_text() == template.read_text()
    runtime.write_text('engine:\n  max_steps: 123\n')
    template.write_text('engine:\n  max_steps: 80\n')
    _ensure_default_data_configs(tmp_path, tmp_path / 'data', Mock())
    assert runtime.read_text() == 'engine:\n  max_steps: 123\n'


def test_listener_owns_its_port_and_never_replaces_an_existing_service(tmp_path):
    with desktop.bind_local(tmp_path, 0) as first:
        host, port = first.getsockname()
        assert host == '127.0.0.1'
        first.listen()
        with pytest.raises(OSError):
            desktop.bind_local(tmp_path, port)
        with desktop.bind_local(tmp_path, 0) as second:
            alternate = second.getsockname()[1]
            assert alternate != port
            with socket.create_connection((host, port), timeout=2):
                pass
    with desktop.bind_local(tmp_path, 0) as again:
        assert again.getsockname()[1] == alternate


def test_desktop_waits_for_ready_and_closes_workers_before_http(tmp_path, capsys):
    server = SimpleNamespace(started=False, should_exit=False)
    manager = Mock(_restart_pending=False)
    order = []

    async def serve(*, sockets):
        assert len(sockets) == 1
        assert capsys.readouterr().out == ''
        server.started = True
        while not server.should_exit:
            await asyncio.sleep(0.01)
        order.append('exit')

    server.serve = serve
    manager.stop_engine.side_effect = lambda: order.append('workers')
    sock = desktop.bind_local(tmp_path, 0)
    port = sock.getsockname()[1]
    with patch.object(desktop, 'os', SimpleNamespace(read=lambda *_: b'')):
        asyncio.run(asyncio.wait_for(desktop.serve(server, sock, manager), 3))
    assert capsys.readouterr().out == f'CLONOTH_READY {port}\n'
    assert order == ['workers', 'exit'] and sock.fileno() == -1


def test_windows_worker_is_not_terminated_before_reporting():
    process = Mock(pid=9)
    process.poll.return_value = None
    manager = SimpleNamespace(engines=[ManagedProcess('engine-1', process, None)],
                              stop_wait_timeout_sec=45, _log=Mock())
    with patch('supervisor.process_manager.sys', SimpleNamespace(platform='win32')):
        ProcessManager.stop_engine(manager)
    process.stdin.close.assert_called_once()
    process.wait.assert_called_once()
    process.terminate.assert_not_called()
    process.kill.assert_not_called()
