"""No test in this file opens the desktop, registers a hotkey or reads a real TTY."""
import asyncio
import importlib
import io
import queue
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from plugins.computer_use.worker import consent


class FakeWindows:
    """Dispatch simulated Win32 messages on the actual consent thread."""

    def __init__(self):
        self.commands = queue.Queue()
        self.shown = threading.Event()
        self.windows = {}
        self.templates = {}
        self.visible = set()
        self.focus = None
        self.registered = None
        self.refuse_hotkey = False
        self.hide_bar = False
        self.rects = {}
        self.c = SimpleNamespace(
            WS_POPUP=0x80000000, WS_CLIPCHILDREN=33554432, SS_CENTERIMAGE=512, SS_RIGHT=2, SS_CENTER=1,
            WM_ERASEBKGND=20, WM_CTLCOLORSTATIC=312, WM_DRAWITEM=43, WM_SETFONT=48,
            WM_MOUSEMOVE=512, WM_LBUTTONDOWN=513, WM_LBUTTONUP=514, WM_CAPTURECHANGED=533,
            DEFAULT_CHARSET=1, CLEARTYPE_QUALITY=5, PM_REMOVE=1, WM_QUIT=18, WM_KEYDOWN=256,
            VK_RETURN=13, VK_ESCAPE=27, VK_TAB=9, SWP_NOZORDER=4, BS_OWNERDRAW=11, IDCLOSE=8,
            WS_CHILD=0x40000000, WS_VISIBLE=0x10000000, SS_NOPREFIX=128, WS_TABSTOP=65536,
            WS_EX_TOPMOST=8, WS_EX_TOOLWINDOW=128, WS_EX_NOACTIVATE=0x8000000,
            WS_CAPTION=0xC00000, WS_SYSMENU=0x80000, WS_EX_APPWINDOW=0x40000,
            IDCANCEL=2, IDYES=6, BS_DEFPUSHBUTTON=1, ES_READONLY=2048, ES_AUTOHSCROLL=128,
            WM_COMMAND=273, WM_CLOSE=16, WM_HOTKEY=786, GWL_EXSTYLE=-20,
            MOD_CONTROL=2, MOD_ALT=1, MOD_NOREPEAT=16384, VK_F11=122, HWND_TOPMOST=-1,
            SWP_NOMOVE=2, SWP_NOSIZE=1, SWP_SHOWWINDOW=64, SWP_NOACTIVATE=16,
            MONITOR_DEFAULTTOPRIMARY=1, MONITOR_DEFAULTTONULL=0,
        )
        self.gui = SimpleNamespace(
            dllhandle=123, CreateDialogIndirect=self.create, DestroyWindow=self.destroy,
            GetWindowRect=lambda hwnd: (10, 10, 400, 60), SetWindowPos=self.show,
            IsWindow=lambda hwnd: hwnd in self.windows, IsWindowVisible=self.is_visible,
            IsWindowEnabled=lambda hwnd: True, IsIconic=lambda hwnd: False,
            GetWindowLong=lambda hwnd, field: self.templates[hwnd][0][3],
            GetDlgItem=lambda hwnd, control: hwnd * 1000 + control, SetFocus=self.set_focus,
            RegisterHotKey=self.register, UnregisterHotKey=self.unregister,
            SetForegroundWindow=Mock(), FlashWindow=Mock(), error=OSError,
            UpdateWindow=Mock(), CreateSolidBrush=Mock(), CreateFontIndirect=Mock(), DeleteObject=Mock(),
            LOGFONT=SimpleNamespace, SendMessage=self.send, PeekMessage=self.peek,
            DispatchMessage=lambda msg: self.send(*msg[:4]), TranslateMessage=Mock(),
            SetDlgItemText=Mock(), InvalidateRect=Mock(), GetCursorPos=lambda: (0, 0), WindowFromPoint=lambda _: 0,
        )

    def create(self, instance, template, parent, handlers):
        hwnd = 1 if self.c.WM_HOTKEY in handlers else 2
        self.templates[hwnd] = template
        self.windows[hwnd] = handlers
        return hwnd

    def destroy(self, hwnd):
        self.visible.discard(hwnd)
        del self.windows[hwnd]

    def show(self, hwnd, above, x, y, width, height, flags):
        self.rects[hwnd] = (x, y, width, height)
        if above == self.c.HWND_TOPMOST and flags & self.c.SWP_SHOWWINDOW:
            self.visible.add(hwnd)

    def is_visible(self, hwnd):
        window = hwnd // 1000 or hwnd
        return window in self.visible and not (window == 1 and self.hide_bar)

    def set_focus(self, hwnd):
        self.focus = hwnd
        self.shown.set()

    def register(self, *args):
        if self.refuse_hotkey:
            error = OSError("already registered")
            error.winerror = 1409
            raise error
        self.registered = args

    def unregister(self, hwnd, key):
        if self.registered[:2] == (hwnd, key):
            self.registered = None

    def send(self, hwnd, message, wp, lp):
        # An inactive native button can receive the press without sending BN_CLICKED.
        if hwnd == 1002 and message == self.c.WM_LBUTTONDOWN:
            return 0
        if message != self.c.WM_SETFONT:
            return self.windows[hwnd][message](hwnd, message, wp, lp)

    def peek(self, *_):
        try:
            event = self.commands.get(timeout=0.005)
        except queue.Empty:
            return 0, None
        c = self.c
        hwnd, message, wp, lp = {
            "allow": (2, c.WM_COMMAND, c.IDYES, 2006),
            "details_focus": (2, c.WM_COMMAND, (0x100 << 16) | 101, 2101),
            "deny": (2, c.WM_COMMAND, c.IDCANCEL, 2002),
            "close": (2, c.WM_CLOSE, 0, 0),
            "dismiss": (2, c.WM_COMMAND, c.IDCLOSE, 2008),
            "enter": (2006, c.WM_KEYDOWN, c.VK_RETURN, 0),
            "escape": (2006, c.WM_KEYDOWN, c.VK_ESCAPE, 0),
            "no_button": (2, c.WM_COMMAND, c.IDYES, 0),
            "hotkey": (1, c.WM_HOTKEY, 1, 0),
            "stop": (1, c.WM_COMMAND, c.IDCANCEL, 1002),
            "stop_press": (1002, c.WM_LBUTTONDOWN, 1, 0),
        }[event]
        return 1, (hwnd, message, wp, lp, 0, (0, 0))


@pytest.fixture
def windows(monkeypatch):
    w = FakeWindows()
    api = SimpleNamespace(MonitorFromWindow=lambda hwnd, flags: 1, MonitorFromPoint=lambda point, flags: 1,
                          GetMonitorInfo=lambda handle: {"Work": (0, 0, 1920, 1080)})
    w.api = api
    events = SimpleNamespace(QS_ALLINPUT=127, MsgWaitForMultipleObjects=lambda *args: None)
    monkeypatch.setattr(consent, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(consent, "socket", SimpleNamespace(gethostname=lambda: "test-device"))
    for name, module in {"win32gui": w.gui, "win32con": w.c, "win32api": api, "win32event": events}.items():
        monkeypatch.setitem(sys.modules, name, module)
    module = importlib.import_module('plugins.computer_use.worker.windows_ui')
    for key, value in {'api': api, 'gui': w.gui, 'c': w.c, '_dpi': lambda: 96,
                       '_ui_face': lambda: 'Microsoft YaHei UI'}.items():
        monkeypatch.setattr(module, key, value)
    w.ui = module
    yield w
    assert not w.windows and not w.visible and w.registered is None
    assert w.gui.DeleteObject.call_count == w.gui.CreateSolidBrush.call_count + w.gui.CreateFontIndirect.call_count


@pytest.mark.parametrize("action", ["hotkey", "stop", "stop_press", "window_loss", "off_screen"])
def test_emergency_stop_runs_while_asyncio_is_blocked(windows, action):
    stopped = threading.Event()
    callbacks = []

    def stop():
        callbacks.append(threading.get_ident())
        stopped.set()

    async def exercise():
        device = consent.DeviceConsent(stop)
        try:
            windows.commands.put("details_focus")
            windows.commands.put("allow")
            assert await device.request("session-a", "control", "test-origin")
            assert windows.registered == (1, 1, 0x4003, 0x7A)
            assert windows.visible == {1} and windows.focus == 2002
            assert not await device.request("session-b", "observe", "test-origin")
            text = str(windows.templates[2])
            for item in ("test-device", "test-origin", "session-a", "控制", "剪贴板", "截图", "模型"):
                assert item in text
            assert "Ctrl+Alt+F11" in str(windows.templates[1])
            if action == "window_loss":
                windows.hide_bar = True
            elif action == "off_screen":
                windows.api.MonitorFromWindow = lambda hwnd, flags: None
            else:
                windows.commands.put(action)
            # Intentionally no await here. A callback scheduled on this loop would time out.
            assert stopped.wait(1)
            assert len(callbacks) == 1 and callbacks[0] != threading.get_ident()
        finally:
            device.close()
        assert len(callbacks) == 1

    asyncio.run(exercise())


@pytest.mark.parametrize("failure", ["deny", "close", "dismiss", "enter", "escape", "no_button", "timeout", "hotkey_busy", "hidden_bar"])
def test_windows_fails_closed(windows, monkeypatch, failure):
    stop = Mock()
    device = consent.DeviceConsent(stop)
    if failure == "timeout":
        assert 0 < consent._TIMEOUT < 45
        monkeypatch.setattr(consent, "_TIMEOUT", 0.03)
    elif failure == "hotkey_busy":
        windows.refuse_hotkey = True
    elif failure == "hidden_bar":
        windows.hide_bar = True
        windows.commands.put("allow")
    else:
        windows.commands.put(failure)
    try:
        assert not asyncio.run(asyncio.wait_for(device.request("sid", "observe", "url"), 1))
        expected = {'hotkey_busy': 'hotkey_busy', 'hidden_bar': 'stop_unavailable', 'timeout': 'timeout'}
        assert device.last_error == expected.get(failure, 'declined')
        assert not windows.windows and windows.registered is None
        stop.assert_not_called()
    finally:
        device.close()


def test_background_window_stays_accessible_if_activation_denied(windows):
    windows.gui.SetForegroundWindow.side_effect = OSError('foreground denied')
    windows.gui.SetFocus = Mock(side_effect=OSError('no keyboard focus'))
    windows.commands.put('deny')
    device = consent.DeviceConsent(Mock())
    assert not asyncio.run(device.request('sid', 'control', 'url'))
    windows.gui.FlashWindow.assert_called_once_with(2, True)
    title, _, style, exstyle = windows.templates[2][0]
    assert '计算机操作授权' in title and style & windows.c.WS_POPUP
    assert any(control[2] == windows.c.IDCLOSE for control in windows.templates[2][1:])
    assert exstyle & windows.c.WS_EX_APPWINDOW and exstyle & windows.c.WS_EX_TOPMOST
    assert device.last_error == 'declined'


@pytest.mark.parametrize("cancel", [False, True])
def test_pending_dismissal_and_subsequent_grants(windows, cancel):
    stop = Mock()
    device = consent.DeviceConsent(stop)

    async def exercise():
        pending = asyncio.create_task(device.request("first", "observe", "url"))
        assert await asyncio.to_thread(windows.shown.wait, 1)
        assert windows.registered and windows.visible == {2}
        if cancel:
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        else:
            device.clear()
            assert not await pending
        assert not windows.windows and windows.registered is None
        for mode in ("observe", "control"):
            windows.commands.put("allow")
            assert await device.request("next", mode, "url")
            assert ('控制中' if mode == 'control' else '观察中') in str(windows.templates[1])
            device.clear()
            assert not windows.windows and windows.registered is None
        device.close()
        assert not await device.request("last", "control", "url")
        stop.assert_not_called()

    try:
        asyncio.run(exercise())
    finally:
        device.close()


def test_stop_before_asyncio_resumes_cannot_publish_a_stale_grant(windows):
    stopped = threading.Event()
    device = consent.DeviceConsent(stopped.set)

    async def exercise():
        pending = asyncio.create_task(device.request("pending", "observe", "url"))
        await asyncio.sleep(0)
        # Hold this loop until the GUI thread processes both messages.
        windows.commands.put("allow")
        windows.commands.put("hotkey")
        assert stopped.wait(1)
        assert not await pending

    try:
        asyncio.run(exercise())
    finally:
        device.close()


@pytest.mark.parametrize('dpi', [96, 120, 144, 192])
def test_consent_layout_countdown_and_drag(windows, monkeypatch, dpi):
    from contextlib import ExitStack

    w = windows
    monkeypatch.setattr(w.ui, '_dpi', lambda: dpi)
    with ExitStack() as resources:
        ui = w.ui.WindowsUI(resources, 'control', 30)
        bar = ui.create_bar(Mock())
        resources.callback(w.destroy, bar)
        prompt = ui.create_prompt(Mock(), 'desktop', 's' * 512, 'origin')
        resources.callback(w.destroy, prompt)
        for hwnd in (prompt, bar):
            ui.show(hwnd)
            x, y, width, height = w.rects[hwnd]
            assert x >= 0 and y >= 0 and x + width <= 1920 and y + height <= 1080
            for row in w.templates[hwnd][1:]:
                dx, dy, cw, ch = w.rects[w.gui.GetDlgItem(hwnd, row[2])]
                assert dx >= 0 and dy >= 0 and dx + cw <= width and dy + ch <= height
        assert 's' * 512 in str(w.templates[prompt])
        assert w.templates[bar][0][3] & w.c.WS_EX_NOACTIVATE
        ui.countdown(prompt, 28.95)
        ui.countdown(prompt, 28.05)
        w.gui.SetDlgItemText.assert_called_once_with(prompt, w.ui.CLOCK, '29 秒后自动拒绝')
        w.gui.SetCapture, w.gui.ReleaseCapture = Mock(), Mock()
        w.gui.GetCursorPos = Mock(side_effect=[(14, 16), (-1000, 3000)])
        for event in (w.c.WM_LBUTTONDOWN, w.c.WM_MOUSEMOVE, w.c.WM_LBUTTONUP):
            ui._move(bar, event, 0, 0)
        assert w.rects[bar][:2] == (0, 1080 - height)
        assert ui.drag is None
        w.gui.ReleaseCapture.assert_called_once()


def test_invalid_requests_never_open_a_dialog(windows):
    device = consent.DeviceConsent(Mock())
    for args in (("sid", "other", "url"), ("", "control", "url"), ("sid", "observe", "url\nspoof")):
        assert not asyncio.run(device.request(*args))
    assert not windows.templates


@pytest.mark.parametrize("response", [None, b"\n", b"ALLOW stale\n", b"ALLOW abc123\n"])
def test_terminal_requires_fresh_positive_consent_and_local_stop(monkeypatch, response):
    output = io.StringIO()
    output.isatty = lambda: True
    source = SimpleNamespace(isatty=lambda: response is not None, fileno=lambda: 10)
    data = queue.Queue()
    data.put(response)
    monkeypatch.setattr(consent, "sys", SimpleNamespace(stdin=source, stderr=output, platform="linux"))
    monkeypatch.setattr(consent, "secrets", SimpleNamespace(token_hex=lambda n: "abc123"))
    monkeypatch.setattr(consent, "os", SimpleNamespace(tcgetpgrp=lambda fd: 1, getpgrp=lambda: 1,
                                                      read=lambda fd, n: data.get(timeout=0.2)))

    def ready(inputs, outputs, errors, timeout):
        if data.empty():
            threading.Event().wait(0.01)
        return ([] if data.empty() else inputs, [], [])

    monkeypatch.setattr(consent, "select", SimpleNamespace(select=ready))
    stopped = threading.Event()
    device = consent.DeviceConsent(stopped.set)
    try:
        result = asyncio.run(asyncio.wait_for(device.request("session", "observe", "origin"), 1))
        assert result == (response == b"ALLOW abc123\n")
        assert not stopped.is_set()
        if result:
            text = output.getvalue()
            for word in ("session", "observe", "origin", "截图", "模型", "Ctrl+C", "已启用"):
                assert word in text
            data.put(b"\n")
            assert stopped.wait(1)
    finally:
        device.close()
