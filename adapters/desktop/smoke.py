"""Run on an unused extracted copy, never on a live installation."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import time
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener


def wait_for(check, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            value = check()
            if value:
                return value
        except HTTPError:
            raise
        except (OSError, ValueError):
            pass
        time.sleep(0.3)
    raise TimeoutError(f'No response after {timeout}s: {check}')


def smoke(folder: Path, runner: str | None):
    urlopen = build_opener(ProxyHandler({})).open
    app = folder / 'app'
    data = app / 'data'
    if data.exists():
        raise ValueError('Use a freshly extracted, disposable copy')
    data.mkdir()
    with socket.socket() as occupied:
        occupied.bind(('127.0.0.1', 0))
        occupied.listen()
        old = occupied.getsockname()[1]
        (data / 'desktop.port').write_text(str(old), encoding='ascii')
        command = [str(folder / 'runtime/python.exe'), '-B', '-X', 'utf8', 'main.py', '--desktop', '--port', '0']
        if runner:
            command.insert(0, runner)
        proc = subprocess.Popen(command, cwd=app, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                env={k: v for k, v in os.environ.items() if not k.startswith('CLONOTH_')})
        try:
            def ready():
                if proc.poll() is not None:
                    raise RuntimeError(f'Backend exited with {proc.returncode}')
                port = int((data / 'desktop.port').read_text(encoding='ascii'))
                return port if port != old else None

            port = wait_for(ready)
            base = f'http://127.0.0.1:{port}'
            token = ''

            def call(path, payload=None):
                if proc.poll() is not None:
                    raise RuntimeError(f'Backend exited with {proc.returncode}')
                headers = {'Content-Type': 'application/json'}
                if token:
                    headers['Authorization'] = 'Bearer ' + token
                body = None if payload is None else json.dumps(payload).encode()
                with urlopen(Request(base + path, data=body, headers=headers), timeout=10) as reply:
                    return json.load(reply)

            run = wait_for(lambda: call('/v1/health')['run_id'])
            with urlopen(base + '/web/', timeout=10) as reply:
                assert b'/web/assets/' in reply.read()
            assert call('/v1/admin/auth/status')['mode'] == 'setup'
            credentials = {'username': 'desktop-test', 'password': secrets.token_hex(16)}
            token = call('/v1/admin/auth/setup', credentials)['token']
            assert call('/v1/admin/auth/login', credentials)['ok']
            installed = {p['name'] for p in call('/v1/plugins')['plugins']}
            assert {'ide', 'computer_use'} <= installed
            cu = '/v1/plugins/computer_use/'
            initial = call(cu + 'status')
            assert initial['desktop'] and not initial['running'] and not initial['grant']
            call(cu + 'start', {})
            try:
                def local_worker():
                    current = call(cu + 'status')
                    assert not current['error'], current['error']
                    return any(d['local'] and d['displays'] for d in current['devices'])
                wait_for(local_worker)
                assert call(cu + 'status')['grant'] is None
            finally:
                assert not call(cu + 'stop', {})['running']
            print('PASS: port conflict, UI, setup, login, IDE, CU start/stop without authorization', flush=True)

            def workers():
                # AdminState.workers lists task owners, not idle registered workers.
                events = (data / 'events.jsonl').read_text(encoding='utf-8').splitlines()
                return {row['payload']['worker_id'] for row in map(json.loads, events)
                        if row['run_id'] == run and row['type'] == 'engine_registered'} == {'engine-1', 'engine-2'}

            wait_for(workers)
            assert call('/v1/admin/restart', {'target': 'all'})['scheduled']

            def next_run():
                current = call('/v1/health')['run_id']
                return current if current != run else None

            run = wait_for(next_run)
            wait_for(workers)
            assert int((data / 'desktop.port').read_text()) == port
            print('PASS: two workers and same-origin restart', flush=True)
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=80)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise
        assert proc.returncode == 0, proc.returncode
        assert proc.stdout.read().count(f'CLONOTH_READY {port}'.encode()) == 2
        with socket.socket() as probe:
            assert probe.connect_ex(('127.0.0.1', port)) != 0
        print('PASS: clean exit and closed listener')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('folder', type=Path)
    parser.add_argument('--runner', help='Optional executable for running Windows Python on a build host')
    args = parser.parse_args()
    smoke(args.folder.resolve(), args.runner)
