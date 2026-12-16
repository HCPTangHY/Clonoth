"""CU action tests use an in-memory desktop and never touch the system GUI."""
import asyncio
import base64
import ctypes
import io
import json
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

from PIL import Image

from plugins.computer_use.worker import tools


class ComputerUseActions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.secondary = dict(left=-1280, top=-180, width=1280, height=720)
        self.primary = dict(left=0, top=0, width=800, height=600)
        self.capture = MagicMock()
        self.capture.monitors = [{}, self.secondary, self.primary]
        self.capture.grab.side_effect = lambda m: SimpleNamespace(
            size=(m["width"], m["height"]), rgb=bytes(3 * m["width"] * m["height"]))
        mss = MagicMock()
        mss.mss.return_value.__enter__.return_value = self.capture
        self.gui = MagicMock()
        self.gui.position.return_value = (-640, 180)
        self.gui.FailSafeException = type("FailSafeException", (Exception,), {})
        self.clipboard = "previous"
        self.clip = MagicMock()
        self.clip.paste.side_effect = lambda: self.clipboard
        self.clip.copy.side_effect = lambda text: setattr(self, "clipboard", text)
        self.enterContext(patch.dict(sys.modules, mss=mss, pyautogui=self.gui, pyperclip=self.clip))
        self.win = MagicMock()
        self.enterContext(patch.object(ctypes, "windll", self.win, create=True))
        self.config = {"after_action": False, "delay_ms": 0, "monitor": 1}

    def test_definitions_and_display_selection(self):
        self.assertEqual(len(tools.TOOLS), 12)
        self.assertEqual({k for k, v in tools.TOOLS.items() if v["read_only"]}, {"screenshot", "wait"})
        for spec in tools.TOOLS.values():
            self.assertTrue(spec["stateful"] and spec["description"] and spec["timeout_sec"] > 0)
            self.assertEqual(spec["input_schema"]["type"], "object")
        json.dumps(tools.TOOLS)
        self.assertEqual(tools.displays(), [dict(id=1, width=1280, height=720, primary=False),
                                            dict(id=2, width=800, height=600, primary=True)])
        self.secondary["is_primary"] = True
        self.assertTrue(tools.displays()[0]["primary"])

    async def test_secondary_screen_resize_and_cursor(self):
        result = await tools.execute("screenshot", {}, {**self.config, "format": "png", "max_width": 640})
        self.assertTrue(result["ok"], result)
        self.capture.grab.assert_called_once_with(self.secondary)
        data = result["data"]
        self.assertEqual((data["screen_w"], data["screen_h"]), (1280, 720))
        self.assertEqual((data["mouse_norm_x"], data["mouse_norm_y"]), (500, 501))
        attachment, = result["attachments"]
        self.assertEqual(attachment["mime_type"], "image/png")
        with Image.open(io.BytesIO(base64.b64decode(attachment["base64"]))) as image:
            self.assertEqual(image.size, (640, 360))
            self.assertEqual(image.getpixel((320, 180)), (255, 0, 0))
        result = await tools.execute("screenshot", {}, {**self.config, "format": "png", "mark_cursor": False})
        with Image.open(io.BytesIO(base64.b64decode(result["attachments"][0]["base64"]))) as image:
            self.assertIsNone(image.getbbox())

    async def test_primary_jpeg_quality_and_external_pointer(self):
        qualities = []
        for quality in (40, 95):
            result = await tools.execute("screenshot", {}, {"monitor": 0, "format": "jpeg", "quality": quality})
            self.capture.grab.assert_called_with(self.primary)
            self.assertIsNone(result["data"]["mouse_norm_x"])
            attachment, = result["attachments"]
            self.assertEqual(attachment["mime_type"], "image/jpeg")
            with Image.open(io.BytesIO(base64.b64decode(attachment["base64"]))) as image:
                self.assertEqual(image.size, (800, 600))
                self.assertLessEqual(max(hi for lo, hi in image.getextrema()), 3)
                qualities.append(image.quantization[0])
        self.assertNotEqual(*qualities)

    async def test_dpi_context_restored_on_error_and_success(self):
        set_dpi = self.win.user32.SetThreadDpiAwarenessContext
        set_dpi.return_value = 99
        with patch.object(sys, "platform", "win32"):
            result = await tools.execute("mouse_click", {"x": 1000, "y": 0}, self.config)
            self.assertTrue(result["ok"], result)
            self.gui.click.assert_called_once_with(x=-1, y=-180, button="left")
            result = await tools.execute("mouse_click", {"x": 0, "y": 0}, {"monitor": 3})
            self.assertFalse(result["ok"])
            self.gui.click.assert_called_once()
        self.assertEqual(set_dpi.call_args_list, [call(-4), call(99)] * 2)

    async def test_mouse_actions_and_after_action_delay(self):
        with patch.object(tools.asyncio, "sleep", new_callable=AsyncMock) as sleep:
            result = await tools.execute("mouse_double_click", {"x": 0, "y": 1000, "button": "right"},
                                         {"after_action": True, "delay_ms": 3000, "monitor": 1})
            self.gui.doubleClick.assert_called_once_with(x=-1280, y=539, button="right")
            sleep.assert_awaited_once_with(3)
            self.assertEqual(len(result["attachments"]), 1)
        result = await tools.execute("mouse_hover", {"x": 1000, "y": 1000, "duration": 0}, self.config)
        self.assertNotIn("attachments", result)
        self.gui.moveTo.assert_called_with(-1, 539, _pause=False)
        with patch.object(sys, "platform", "linux"):
            await tools.execute("mouse_scroll", {"scroll_y": 2, "scroll_x": -1}, self.config)
        self.gui.scroll.assert_called_once_with(-2)
        self.gui.hscroll.assert_called_once_with(-1)
        self.capture.grab.assert_called_once()

    async def test_windows_horizontal_scroll_uses_horizontal_event(self):
        with patch.object(sys, "platform", "win32"):
            result = await tools.execute("mouse_scroll", {"scroll_x": -120}, self.config)
        self.assertTrue(result["ok"], result)
        self.gui.failSafeCheck.assert_called_once()
        self.gui.scroll.assert_not_called()
        self.gui.hscroll.assert_not_called()
        self.win.user32.mouse_event.assert_called_once_with(0x1000, 0, 0, -120, 0)

    async def test_cancellation_releases_mouse_during_hold_and_drag(self):
        for name, coords in (("mouse_click", dict(x=2, y=3)),
                             ("mouse_drag", dict(start_x=0, start_y=0, end_x=200, end_y=300))):
            self.gui.reset_mock()
            task = asyncio.create_task(tools.execute(name, {**coords, "duration": 10, "button": "right"}, self.config))
            await asyncio.sleep(0)
            self.gui.mouseDown.assert_called_once_with(button="right", _pause=False)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.gui.mouseUp.assert_called_once_with(button="right", _pause=False)
            self.capture.grab.assert_not_called()

    async def test_drag_corner_stop_still_releases_button(self):
        self.gui.mouseUp.side_effect = self.gui.FailSafeException("corner")
        result = await tools.execute("mouse_drag", dict(start_x=0, start_y=0, end_x=1000, end_y=1000,
                                                        duration=0), self.config)
        self.assertFalse(result["ok"])
        self.gui.platformModule._mouseUp.assert_called_once_with(-640, 180, "left")

    async def test_clipboard_cancel_and_concurrent_user_copy(self):
        for overwrite in (False, True):
            task = asyncio.create_task(tools.execute("keyboard_type", {"text": "中文"}, self.config))
            await asyncio.sleep(0)
            self.assertEqual(self.clipboard, "中文")
            if overwrite:
                self.clipboard = "newer"
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(self.clipboard, "newer" if overwrite else "previous")

    async def test_click_and_type_clear_and_press(self):
        with patch.object(tools.asyncio, "sleep", new_callable=AsyncMock):
            result = await tools.execute("click_and_type", dict(x=0, y=0, text="测试"), self.config)
        self.assertTrue(result["data"]["cleared"])
        self.assertEqual(self.clipboard, "previous")
        self.assertNotIn("测试", json.dumps(result, ensure_ascii=False))
        self.gui.click.assert_called_once_with(x=-1280, y=-180)
        self.gui.press.assert_called_once_with("delete")
        await tools.execute("keyboard_press", {"keys": ["ctrl", "c"]}, self.config)
        self.gui.hotkey.assert_called_with("ctrl", "c")
        await tools.execute("clear_text", {}, self.config)
        self.assertEqual(self.gui.press.call_count, 2)
        self.gui.hotkey.side_effect = RuntimeError("paste failed")
        result = await tools.execute("keyboard_type", {"text": "test"}, self.config)
        self.assertFalse(result["ok"])
        self.assertEqual(self.clipboard, "previous")

    async def test_no_gui_for_wait_without_capture_and_task_complete(self):
        with patch.dict(sys.modules, mss=None, pyautogui=None, pyperclip=None):
            wait = await tools.execute("wait", {"seconds": 0}, self.config)
            self.assertEqual(wait["data"]["seconds"], 0)
            done = await tools.execute("task_complete", {"summary": "done", "success": True}, {})
            self.assertTrue(done["data"]["task_complete"])
            self.assertNotIn("attachments", done)

    async def test_non_text_windows_clipboard_is_left_alone(self):
        self.win.user32.CountClipboardFormats.return_value = 1
        self.win.user32.IsClipboardFormatAvailable.return_value = False
        with patch.object(sys, "platform", "win32"):
            result = await tools.execute("keyboard_type", {"text": "test", "clear_existing": True}, self.config)
        self.assertFalse(result["ok"])
        self.clip.copy.assert_not_called()
        self.gui.hotkey.assert_not_called()

    async def test_capture_error_preserves_completed_action(self):
        self.capture.grab.side_effect = OSError("capture failed")
        result = await tools.execute("mouse_click", {"x": 100, "y": 100}, {"delay_ms": 0})
        self.assertTrue(result["ok"], result)
        self.assertIn("capture failed", result["data"]["result"])
        self.gui.click.assert_called_once()
        self.assertFalse((await tools.execute("screenshot", {}, self.config))["ok"])

    async def test_invalid_input_never_reaches_desktop(self):
        for name, args in (("unknown", {}), ("mouse_click", {"x": -1, "y": 1}),
                           ("mouse_click", {"x": 0, "y": 0, "duration": float("nan")}),
                           ("keyboard_press", {"keys": []}), ("keyboard_type", {"text": 123}),
                           ("click_and_type", {"x": 1}), ("wait", {"seconds": True}),
                           ("screenshot", {"monitor": 1})):
            self.assertFalse((await tools.execute(name, args, self.config))["ok"])
        for key, value in (("monitor", -1), ("delay_ms", 3001), ("format", "gif"), ("max_width", 4000),
                           ("mark_cursor", "false"), ("quality", 39), ("after_action", 1)):
            self.assertFalse((await tools.execute("clear_text", {}, {key: value}))["ok"])
        self.assertFalse(self.gui.mock_calls or self.clip.mock_calls or self.capture.mock_calls)
