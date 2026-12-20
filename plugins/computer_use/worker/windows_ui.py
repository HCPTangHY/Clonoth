"""Native Windows presentation for the device-local consent thread."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import math

import win32api as api
import win32con as c
import win32gui as gui


# Duties palette, as COLORREF (0x00bbggrr).
PAPER, PANEL, EDGE = 0xEEF0F1, 0xE5E7E8, 0xCCCCCC
INK, SECONDARY, MUTED = 0x252525, 0x4A4A4A, 0x636363
ACCENT, LIGHT = 0x2CAFFE, 0xFAFAFA
PROMPT, BAR = (536, 360), (348, 44)
CLOCK = 20


class _DrawItem(ctypes.Structure):
    _fields_ = [(name, wintypes.UINT) for name in ('kind', 'id', 'item', 'action', 'state')] + [
        ('window', wintypes.HWND), ('dc', wintypes.HDC), ('rect', wintypes.RECT), ('data', ctypes.c_size_t),
    ]


def _dpi():
    # Only this short-lived UI thread changes DPI context. Leave capture and input threads alone.
    set_context = getattr(ctypes.windll.user32, 'SetThreadDpiAwarenessContext', None)
    if set_context:
        set_context(ctypes.c_void_p(-2))  # System-aware, windows stay on the primary display.
    get_dpi = getattr(ctypes.windll.user32, 'GetDpiForSystem', None)
    return get_dpi() if get_dpi else 96


def _ui_face():
    names = set()
    dc = gui.GetDC(0)
    try:
        gui.EnumFontFamilies(dc, None, lambda font, *_: names.add(font.lfFaceName) or 1)
    finally:
        gui.ReleaseDC(0, dc)
    choices = ('Microsoft YaHei UI', 'Microsoft YaHei', 'Noto Sans CJK SC', 'WenQuanYi Micro Hei', 'SimSun')
    return next((face for face in choices if face in names), 'Microsoft YaHei UI')


class WindowsUI:
    """All handles belong to one prompt and are disposed after its windows close."""

    def __init__(self, cleanup, mode, timeout):
        self.control = mode == 'control'
        self.seconds = self.timeout = math.ceil(timeout)
        dpi = _dpi()
        self.work = api.GetMonitorInfo(api.MonitorFromPoint((0, 0), c.MONITOR_DEFAULTTOPRIMARY))['Work']
        left, top, right, bottom = self.work
        self.scale = min(dpi / 96, (right - left) / PROMPT[0], (bottom - top) / PROMPT[1])
        self.bar = None
        self.drag = None
        self.hover = None
        self.brushes = {}
        for color in (PAPER, PANEL, EDGE, INK, SECONDARY, MUTED, ACCENT, LIGHT):
            brush = gui.CreateSolidBrush(color)
            cleanup.callback(gui.DeleteObject, brush)
            self.brushes[color] = brush
        self.fonts = {}
        ui = _ui_face()
        for key, size, weight, face in (
            ('title', 20, 600, ui), ('body', 14, 400, ui),
            ('label', 12, 400, ui), ('button', 14, 600, ui),
            ('brand', 16, 700, 'Segoe UI'), ('mono', 12, 600, 'Consolas'),
        ):
            font = gui.LOGFONT()
            font.lfFaceName, font.lfHeight, font.lfWeight = face, -self.px(size), weight
            font.lfCharSet, font.lfQuality = c.DEFAULT_CHARSET, c.CLEARTYPE_QUALITY
            handle = gui.CreateFontIndirect(font)
            cleanup.callback(gui.DeleteObject, handle)
            self.fonts[key] = handle

    def px(self, n):
        return round(n * self.scale)

    def create_bar(self, stop):
        self.bar = self._create('Clonoth', c.WS_EX_TOOLWINDOW | c.WS_EX_NOACTIVATE, [
            ('Static', 'Clonoth', 10, (24, 0, 68, 44), 'brand'),
            ('Static', '控制中' if self.control else '观察中', 11, (96, 0, 48, 44), 'button'),
            ('Static', 'Ctrl+Alt+F11', 12, (160, 0, 92, 44), 'mono'),
            ('Button', '立即停止', c.IDCANCEL, (252, 6, 90, 32), 'button'),
        ], {c.WM_COMMAND: stop, c.WM_CLOSE: stop, c.WM_HOTKEY: stop})
        return self.bar

    def create_prompt(self, decide, device, session, origin):
        title = '允许本会话控制这台电脑吗？' if self.control else '允许本会话查看屏幕吗？'
        detail = ('AI 可以截取屏幕、操作鼠标和键盘，并使用剪贴板。' if self.control else
                  'AI 只能查看屏幕，不能操作鼠标、键盘或剪贴板。')
        rows = [
            ('Button', '拒绝', c.IDCANCEL, (284, 300, 96, 40), 'button'),
            ('Button', '允许本会话', c.IDYES, (392, 300, 120, 40), 'button'),
            ('Static', 'Clonoth', 10, (56, 4, 72, 44), 'brand'),
            ('Static', '计算机操作', 11, (144, 4, 108, 44), 'body'),
            ('Static', f'{self.seconds} 秒后自动拒绝', CLOCK, (316, 4, 152, 44), 'label'),
            ('Button', '关闭', c.IDCLOSE, (480, 10, 32, 32), 'body'),
            ('Static', title, 21, (24, 68, 488, 32), 'title'),
            ('Static', detail, 22, (24, 100, 488, 24), 'body'),
            ('Static', '截图会发送给 AI 模型，可能包含密码、消息等隐私信息。', 23, (36, 252, 476, 28), 'body'),
            ('Static', '紧急停止', 24, (24, 300, 68, 40), 'body'),
            ('Static', 'Ctrl+Alt+F11', 25, (92, 308, 104, 24), 'mono'),
        ]
        for i, (label, value) in enumerate((('设备', device), ('会话', session), ('来源', origin))):
            y = 144 + 32 * i
            rows.append(('Static', label, 30 + i, (40, y, 48, 32), 'label'))
            rows.append(('Edit', value, 100 + i, (96, y + 7, 400, 22), 'body'))
        return self._create('Clonoth · 计算机操作授权', c.WS_EX_APPWINDOW, rows,
                            {c.WM_COMMAND: decide, c.WM_CLOSE: decide})

    def _create(self, title, exstyle, rows, handlers):
        # Place controls in scaled pixels after creation: dialog units change with the fallback font.
        template = [[title, (0, 0, 1, 1), c.WS_POPUP | c.WS_CLIPCHILDREN, c.WS_EX_TOPMOST | exstyle]]
        styles = {'Static': c.SS_NOPREFIX | c.SS_CENTERIMAGE, 'Button': c.BS_OWNERDRAW | c.WS_TABSTOP,
                  'Edit': c.ES_READONLY | c.ES_AUTOHSCROLL | c.WS_TABSTOP}
        for kind, text, ident, _, _ in rows:
            style = c.WS_CHILD | c.WS_VISIBLE | styles[kind]
            if ident == CLOCK:
                style |= c.SS_RIGHT
            elif ident == 25:
                style |= c.SS_CENTER
            template.append([kind, text, ident, (0, 0, 1, 1), style])
        hwnd = gui.CreateDialogIndirect(gui.dllhandle, template, 0, {
            **handlers, c.WM_ERASEBKGND: self._paint, c.WM_CTLCOLORSTATIC: self._colors,
            c.WM_DRAWITEM: self._button, c.WM_LBUTTONDOWN: self._move, c.WM_MOUSEMOVE: self._move,
            c.WM_LBUTTONUP: self._move, c.WM_CAPTURECHANGED: self._move,
        })
        try:
            for _, _, ident, rect, font in rows:
                child = gui.GetDlgItem(hwnd, ident)
                gui.SendMessage(child, c.WM_SETFONT, self.fonts[font], 0)
                gui.SetWindowPos(child, 0, *map(self.px, rect), c.SWP_NOACTIVATE | c.SWP_NOZORDER)
        except Exception:
            gui.DestroyWindow(hwnd)
            raise
        return hwnd

    def show(self, hwnd):
        bar = hwnd == self.bar
        width, height = map(self.px, BAR if bar else PROMPT)
        left, top, right, bottom = self.work
        x, y = (left + right - width) // 2, (top + bottom - height) // 2
        flags = c.SWP_SHOWWINDOW
        if bar:
            x, y = right - width - self.px(16), top + self.px(12)
            flags |= c.SWP_NOACTIVATE
        self.hover = self.drag = None
        ids = (c.IDCANCEL,) if bar else (c.IDCANCEL, c.IDYES, c.IDCLOSE)
        self.buttons = {gui.GetDlgItem(hwnd, ident) for ident in ids}
        gui.SetWindowPos(hwnd, c.HWND_TOPMOST, x, y, width, height, flags)
        gui.UpdateWindow(hwnd)

    def _paint(self, hwnd, message, dc, lparam):
        def fill(color, *box):
            gui.FillRect(dc, tuple(map(self.px, box)), self.brushes[color])

        if hwnd == self.bar:
            fill(INK, 0, 0, *BAR)
            for x in (8, 13):
                for y in (16, 21, 26):
                    fill(EDGE, x, y, x + 2, y + 2)
            fill(MUTED, 147, 14, 148, 30)
        else:
            fill(PAPER, 0, 0, *PROMPT)
            gui.FrameRect(dc, gui.GetClientRect(hwnd), self.brushes[EDGE])
            # Monitor mark, header separator and the remaining confirmation time.
            fill(INK, 24, 16, 46, 32)
            fill(ACCENT, 26, 18, 44, 30)
            fill(INK, 34, 32, 36, 35)
            fill(INK, 29, 35, 41, 37)
            fill(EDGE, 130, 18, 131, 34)
            fill(EDGE, 1, 52, 535, 54)
            fill(ACCENT, 1, 52, 1 + 534 * self.seconds / self.timeout, 54)
            fill(PANEL, 24, 136, 512, 248)
            fill(ACCENT, 24, 258, 27, 274)
        return 1

    def _colors(self, hwnd, message, dc, child):
        ident = gui.GetDlgCtrlID(child)
        if hwnd == self.bar:
            bg, text = INK, {10: LIGHT, 11: ACCENT}.get(ident, EDGE)
        else:
            bg = PANEL if ident >= 30 or ident == 25 else PAPER
            text = MUTED if ident in (CLOCK, 30, 31, 32) else SECONDARY if ident in (11, 22, 23, 24) else INK
        gui.SetTextColor(dc, text)
        gui.SetBkColor(dc, bg)
        return self.brushes[bg]

    def _button(self, hwnd, message, ident, ptr):
        item = _DrawItem.from_address(ptr)
        dc, child = item.dc, item.window
        w, h = item.rect.right, item.rect.bottom
        active = child == self.hover or item.state & c.ODS_SELECTED
        if hwnd == self.bar:
            bg, text = (LIGHT if active else ACCENT), INK
        elif ident == c.IDYES:
            bg, text = (SECONDARY if active else INK), LIGHT
        else:
            bg, text = (PANEL if active else PAPER), INK
        gui.FillRect(dc, (0, 0, w, h), self.brushes[bg])
        if hwnd != self.bar and ident == c.IDCANCEL:
            edge = INK if item.state & c.ODS_FOCUS else EDGE
            gui.FrameRect(dc, (0, 0, w, h), self.brushes[edge])
        elif item.state & c.ODS_FOCUS:
            d = self.px(3)
            gui.FrameRect(dc, (d, d, w - d, h - d), self.brushes[text])
        caption = '×' if ident == c.IDCLOSE else gui.GetWindowText(child)
        offset = self.px(1) if item.state & c.ODS_SELECTED else 0
        left = 0
        if hwnd == self.bar:
            gui.FillRect(dc, tuple(map(self.px, (10, 12, 18, 20))), self.brushes[INK])
            left = self.px(14)
        old = gui.SelectObject(dc, self.fonts['title' if ident == c.IDCLOSE else 'button'])
        try:
            gui.SetBkMode(dc, c.TRANSPARENT)
            gui.SetTextColor(dc, text)
            gui.DrawText(dc, caption, -1, (left, offset, w, h + offset), c.DT_SINGLELINE | c.DT_VCENTER | c.DT_CENTER)
        finally:
            gui.SelectObject(dc, old)
        return 1

    def countdown(self, hwnd, remaining):
        seconds = max(0, math.ceil(remaining))
        if seconds != self.seconds:
            self.seconds = seconds
            gui.SetDlgItemText(hwnd, CLOCK, f'{seconds} 秒后自动拒绝')
            gui.InvalidateRect(hwnd, tuple(map(self.px, (1, 52, 535, 54))), True)

    def _move(self, hwnd, message, wparam, lparam):
        # Avoid the modal system move loop: emergency stop and timeout must keep running.
        if message == c.WM_LBUTTONDOWN and (hwnd == self.bar or (lparam >> 16) < self.px(52)):
            x, y = gui.GetCursorPos()
            left, top, _, _ = gui.GetWindowRect(hwnd)
            self.drag = x - left, y - top
            gui.SetCapture(hwnd)
        elif self.drag and message == c.WM_MOUSEMOVE:
            x, y = gui.GetCursorPos()
            left, top, right, bottom = self.work
            w, h = map(self.px, BAR if hwnd == self.bar else PROMPT)
            x = max(left, min(right - w, x - self.drag[0]))
            y = max(top, min(bottom - h, y - self.drag[1]))
            gui.SetWindowPos(hwnd, c.HWND_TOPMOST, x, y, 0, 0, c.SWP_NOSIZE | c.SWP_NOACTIVATE)
        elif self.drag and message in (c.WM_LBUTTONUP, c.WM_CAPTURECHANGED):
            self.drag = None
            if message == c.WM_LBUTTONUP:
                gui.ReleaseCapture()
        return 1

    def pump(self, hwnd):
        # Modeless dialogs need explicit keyboard handling. Enter never grants access.
        for _ in range(64):  # Recheck the deadline and cancellation under continuous input.
            ready, msg = gui.PeekMessage(0, 0, 0, c.PM_REMOVE)
            if not ready:
                break
            target, kind, key, *_ = msg
            if kind == c.WM_QUIT:
                return False
            # The non-activating bar can miss BN_CLICKED. Revoke on press, before
            # the button needs focus or mouse capture. Never do this for approval.
            if hwnd == self.bar and kind == c.WM_LBUTTONDOWN and target == gui.GetDlgItem(hwnd, c.IDCANCEL):
                gui.SendMessage(hwnd, c.WM_COMMAND, c.IDCANCEL, target)
                return False
            if kind == c.WM_KEYDOWN and hwnd != self.bar:
                if key in (c.VK_ESCAPE, c.VK_RETURN):
                    gui.SendMessage(hwnd, c.WM_CLOSE, 0, 0)
                    return True
                if key == c.VK_TAB:
                    previous = api.GetKeyState(c.VK_SHIFT) < 0
                    gui.SetFocus(gui.GetNextDlgTabItem(hwnd, gui.GetFocus(), previous))
                    continue
            gui.TranslateMessage(msg)
            gui.DispatchMessage(msg)
        # A non-activating window may stop receiving mouse messages outside its bounds.
        if self.drag:
            if api.GetAsyncKeyState(c.VK_LBUTTON) & 0x8000:
                self._move(hwnd, c.WM_MOUSEMOVE, 0, 0)
            else:
                self._move(hwnd, c.WM_LBUTTONUP, 0, 0)
        child = gui.WindowFromPoint(gui.GetCursorPos())
        if child != self.hover:
            for button in (self.hover, child):
                if button in self.buttons:
                    gui.InvalidateRect(button, None, False)
            self.hover = child
        return True
