"""Device-local approval and emergency stop. No desktop access on import."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import ExitStack, suppress
import logging
import os
import secrets
import select
import socket
import sys
import threading
import time

logger = logging.getLogger(__name__)
_TIMEOUT = 30
_MODES = {"observe": "仅观察 (observe)", "control": "控制鼠标和键盘 (control)"}
_WARNING = "屏幕截图会发送给 AI 模型，可能包含密码、消息和其他隐私信息。"


class DeviceConsent:
    """One pending or active grant per device. Only clear() permits reuse."""

    def __init__(self, on_stop: Callable[[], None]):
        self._on_stop = on_stop
        self._lock = threading.Lock()
        self._current: _Prompt | None = None
        self._closed = False
        self.last_error = ""

    async def request(self, session_id: str, mode: str, origin: str) -> bool:
        self.last_error = "invalid_request"
        if not isinstance(mode, str) or mode not in _MODES or not all(
            isinstance(s, str) and s.strip() and s.isprintable() and len(s) <= 512
            for s in (session_id, origin)
        ):
            return False
        with self._lock:
            if self._closed or self._current is not None:
                self.last_error = "device_busy"
                return False
            prompt = _Prompt(self._on_stop, session_id, mode, origin)
            prompt.start()
            self._current = prompt
        try:
            # Cancellation belongs to this request, never to a subsequent grant.
            approved = await asyncio.shield(asyncio.wrap_future(prompt.result))
        except asyncio.CancelledError:
            self._dismiss(prompt)
            raise
        if not approved:
            self._dismiss(prompt)
            self.last_error = prompt.error
            return False
        with self._lock:
            active = self._current is prompt and not self._closed and not prompt.dismissed.is_set()
            self.last_error = "" if active else "cancelled"
            return active

    def _dismiss(self, prompt: _Prompt | None) -> None:
        if prompt is None:
            return
        prompt.dismissed.set()
        if threading.current_thread() is not prompt:
            prompt.join()
        with self._lock:
            if self._current is prompt:
                self._current = None

    def clear(self) -> None:
        with self._lock:
            prompt = self._current
        self._dismiss(prompt)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            prompt = self._current
        self._dismiss(prompt)


class _Prompt(threading.Thread):
    def __init__(self, on_stop: Callable[[], None], session_id: str, mode: str, origin: str):
        super().__init__(name="cu-device-consent", daemon=True)
        self.on_stop = on_stop
        self.session_id = session_id
        self.mode = mode
        self.origin = origin
        self.dismissed = threading.Event()
        self.result: Future[bool] = Future()
        self.deadline = time.monotonic() + _TIMEOUT
        self.error = "device_unavailable"

    def run(self) -> None:
        try:
            device = socket.gethostname()
            if not device or not device.isprintable():
                return
            if sys.platform == "win32":
                self.error = "windows_unavailable"
                self._windows(device)
            else:
                self.error = "terminal_unavailable"
                self._terminal(device)
        except Exception as exc:
            if self.error == "hotkey_failed" and getattr(exc, "winerror", None) == 1409:
                self.error = "hotkey_busy"
            logger.exception("Device consent failed (%s)", self.error)
        finally:
            if not self.result.done():
                if time.monotonic() >= self.deadline:
                    self.error = "timeout"
                self.result.set_result(False)
            else:
                # Loss of the status window, terminal, or message pump revokes control.
                self._emergency_stop()

    def _approve(self) -> bool:
        if self.dismissed.is_set() or time.monotonic() >= self.deadline:
            return False
        self.result.set_result(True)
        return True

    def _emergency_stop(self) -> None:
        if not self.dismissed.is_set():
            self.dismissed.set()
            self.on_stop()  # Runs here even if the worker's asyncio loop is blocked.

    def _terminal(self, device: str) -> None:
        source, output = sys.stdin, sys.stderr
        if not source or not output or not source.isatty() or not output.isatty():
            return
        fd = source.fileno()
        if os.tcgetpgrp(fd) != os.getpgrp():
            return
        answer = "ALLOW " + secrets.token_hex(3)
        output.write(f"\nClonoth · {_MODES[self.mode]}\n设备：{device}\n会话：{self.session_id}\n"
                     f"来源：{self.origin}\n{_WARNING}\n{_TIMEOUT} 秒内输入 {answer} 并回车以授权，"
                     "其他输入拒绝。授权后按回车或 Ctrl+C 停止。\n")
        output.flush()
        try:
            while not self.dismissed.is_set():
                if not self.result.done() and time.monotonic() >= self.deadline:
                    return
                if os.tcgetpgrp(fd) != os.getpgrp():
                    return
                if not select.select([fd], [], [], 0.05)[0]:
                    continue
                line = os.read(fd, 1024)
                if self.result.done() or line != (answer + "\n").encode():
                    self.error = "declined"
                    return
                output.write(f"Clonoth · {_MODES[self.mode]} · 已启用 · 按回车或 Ctrl+C 停止\n")
                output.flush()
                if not self._approve():
                    return
        finally:
            output.write("Clonoth · 已停止或未授权\n")
            output.flush()

    def _windows(self, device: str) -> None:
        import win32api
        import win32con as c
        import win32event
        import win32gui as gui

        from .windows_ui import WindowsUI

        hotkey = 1

        def stop(hwnd, message, wparam, lparam):
            self._emergency_stop()
            return 1

        allow = False

        def decide(hwnd, message, wparam, lparam):
            nonlocal allow
            # Focus changes on the read-only details also send WM_COMMAND.
            if message == c.WM_COMMAND and wparam & 0xFFFF in (100, 101, 102):
                return 0
            if message == c.WM_COMMAND and wparam == c.IDYES and yes_button and lparam == yes_button:
                allow = True
            else:
                self.error = "declined"
                self.dismissed.set()
            return 1

        def visible(hwnd, control):
            button_hwnd = gui.GetDlgItem(hwnd, control)
            return (gui.IsWindowVisible(hwnd) and not gui.IsIconic(hwnd)
                    and gui.GetWindowLong(hwnd, c.GWL_EXSTYLE) & c.WS_EX_TOPMOST
                    and button_hwnd and gui.IsWindowVisible(button_hwnd) and gui.IsWindowEnabled(button_hwnd)
                    and win32api.MonitorFromWindow(button_hwnd, c.MONITOR_DEFAULTTONULL))

        def pump(window):
            # Keep hotkeys and clear() responsive, even while moving the bar.
            win32event.MsgWaitForMultipleObjects((), False, 50, win32event.QS_ALLINPUT)
            return ui.pump(window)

        with ExitStack() as cleanup:
            ui = WindowsUI(cleanup, self.mode, _TIMEOUT)
            self.error = "stop_unavailable"
            bar = ui.create_bar(stop)
            cleanup.callback(gui.DestroyWindow, bar)
            # pywin32 raises on failure (including a reserved or occupied key).
            self.error = "hotkey_failed"
            gui.RegisterHotKey(bar, hotkey, c.MOD_CONTROL | c.MOD_ALT | c.MOD_NOREPEAT, c.VK_F11)
            cleanup.callback(gui.UnregisterHotKey, bar, hotkey)
            self.error = "window_unavailable"
            if self.dismissed.is_set():
                return
            yes_button = None
            dialog = ui.create_prompt(decide, device, self.session_id, self.origin)
            try:
                yes_button = gui.GetDlgItem(dialog, c.IDYES)
                ui.show(dialog)
                # A background worker may show a window but Windows can deny activation.
                # Keep the topmost dialog reachable from the taskbar in that case.
                with suppress(gui.error):
                    try:
                        gui.SetForegroundWindow(dialog)
                    except gui.error:
                        gui.FlashWindow(dialog, True)
                    # Enter defaults to refusal. Only a click on the allow button grants access.
                    gui.SetFocus(gui.GetDlgItem(dialog, c.IDCANCEL))
                while not self.dismissed.is_set() and time.monotonic() < self.deadline:
                    if not visible(dialog, c.IDCANCEL) or not visible(dialog, c.IDYES) or not gui.IsWindow(bar):
                        return
                    if allow:
                        break
                    ui.countdown(dialog, self.deadline - time.monotonic())
                    if not pump(dialog):
                        return
                else:
                    return
            finally:
                gui.DestroyWindow(dialog)

            self.error = "stop_unavailable"
            ui.show(bar)
            if not visible(bar, c.IDCANCEL) or not self._approve():
                return
            while not self.dismissed.is_set() and pump(bar) and visible(bar, c.IDCANCEL):
                pass
