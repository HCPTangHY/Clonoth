"""Run with the packaged Windows Python in an isolated test desktop.
Only interact with our own test dialogs. No network, desktop tools or real grants.
"""
import asyncio
import os
import sys
import threading


def run():
    import win32con as c
    import win32gui as gui
    import win32process
    from plugins.computer_use.worker import consent

    def visible_windows():
        result = []
        def collect(hwnd, _):
            if (win32process.GetWindowThreadProcessId(hwnd)[1] == os.getpid()
                    and gui.GetClassName(hwnd) == '#32770' and gui.IsWindowVisible(hwnd)):
                result.append(hwnd)
            return True
        gui.EnumWindows(collect, None)
        return result

    async def wait_for_window(task):
        async with asyncio.timeout(6):
            while not (windows := visible_windows()):
                if task.done():
                    raise AssertionError(f'No window, premature result {task.result()!r}')
                await asyncio.sleep(.025)
        assert len(windows) == 1
        hwnd = windows[0]
        print('visible', gui.GetWindowText(hwnd), gui.GetWindowRect(hwnd), flush=True)
        return hwnd

    async def check():
        stopped = threading.Event()
        device = consent.DeviceConsent(stopped.set)
        gui.RegisterHotKey(0, 77, c.MOD_ALT | c.MOD_CONTROL | c.MOD_NOREPEAT, c.VK_F11)
        try:
            assert not await asyncio.wait_for(device.request('local-smoke', 'control', 'offline-ui-test'), 5)
            assert device.last_error == 'hotkey_busy' and not visible_windows()
            print('PASS hotkey collision', flush=True)
        finally:
            gui.UnregisterHotKey(0, 77)
        for action in ('deny', 'allow', 'cancel', 'stop'):
            try:
                pending = asyncio.create_task(device.request('local-smoke', 'observe', 'offline-ui-test'))
                hwnd = await wait_for_window(pending)
                # Never synchronously send WM_GETTEXT to a Python dialog on another thread.
                assert gui.GetWindowLong(hwnd, c.GWL_EXSTYLE) & c.WS_EX_APPWINDOW
                assert gui.GetDlgItem(hwnd, 101) and gui.GetDlgItem(hwnd, c.IDYES)
                assert not pending.done()
                if action == 'cancel':
                    device.clear()
                    assert not await pending
                else:
                    button = c.IDCANCEL if action == 'deny' else c.IDYES
                    gui.PostMessage(gui.GetDlgItem(hwnd, button), c.BM_CLICK, 0, 0)
                    accepted = await asyncio.wait_for(pending, 3)
                    assert accepted == (action != 'deny'), action
                    if accepted:
                        bar = await wait_for_window(pending)
                        if action == 'stop':
                            # The status bar deliberately uses WS_EX_NOACTIVATE. BM_CLICK
                            # can fail on an inactive dialog. Exercise its actual stop button.
                            stop = gui.GetDlgItem(bar, c.IDCANCEL)
                            assert stop and gui.IsWindowEnabled(stop)
                            _, _, width, height = gui.GetClientRect(stop)
                            point = (height // 2 << 16) | (width // 2)
                            gui.PostMessage(stop, c.WM_LBUTTONDOWN, c.MK_LBUTTON, point)
                            gui.PostMessage(stop, c.WM_LBUTTONUP, 0, point)
                            assert stopped.wait(2), 'Stop button did not revoke observation'
                assert stopped.is_set() == (action == 'stop')
            finally:
                device.clear()
            assert not visible_windows()
            print('PASS', action, flush=True)
        device.close()
    asyncio.run(check())


if __name__ == '__main__':
    if sys.platform != 'win32':
        raise SystemExit('Use the Windows release interpreter on an isolated desktop')
    run()
