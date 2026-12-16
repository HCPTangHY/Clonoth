"""Local socket and private lifecycle channel for Clonoth Desktop."""
from __future__ import annotations

import asyncio
import os
import socket
import threading
from pathlib import Path


def bind_local(data: Path, port: int) -> socket.socket:
    """Hold the actual listener from port selection through Uvicorn startup."""
    previous = data / 'desktop.port'
    preferred = 0
    if not port and previous.is_file():
        try:
            saved = int(previous.read_text(encoding='ascii'))
            if 1024 <= saved <= 65535:
                preferred = saved
        except (OSError, ValueError):
            pass
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            # POSIX may retain closed connections in TIME_WAIT during a restart.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(('127.0.0.1', port or preferred))
        except OSError:
            if port or not preferred:
                raise
            sock.bind(('127.0.0.1', 0))
        previous.write_text(str(sock.getsockname()[1]), encoding='ascii')
        return sock
    except BaseException:
        sock.close()
        raise


async def serve(server, sock: socket.socket, manager) -> None:
    """Report readiness over stdout. Only the desktop parent owns the input pipe."""
    serving = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        while not server.started and not serving.done():
            await asyncio.sleep(0.03)
        if server.started and not serving.done():
            def wait_for_close() -> None:
                # Keep the HTTP server available until workers finish reporting.
                try:
                    os.read(0, 1)
                finally:
                    if manager is None or not manager._restart_pending:
                        if manager is not None:
                            manager.stop_engine()
                        server.should_exit = True

            threading.Thread(target=wait_for_close, name='desktop-parent', daemon=True).start()
            print(f'CLONOTH_READY {sock.getsockname()[1]}', flush=True)
        await serving
    finally:
        sock.close()
