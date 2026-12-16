"""Canonical tools for an authorized desktop worker. Server-side discovery needs no GUI."""
from __future__ import annotations

import asyncio
import base64
import io
import math
import sys
from contextlib import contextmanager


def _tool(description, required=(), *, timeout=15, read_only=False, **properties):
    return {
        "description": description,
        "input_schema": {
            "type": "object", "properties": {**properties, "reasoning": {"type": "string"}},
            "required": list(required), "additionalProperties": False,
        },
        "timeout_sec": timeout, "stateful": True, "read_only": read_only,
    }


_COORD = {"type": "integer", "minimum": 0, "maximum": 1000}
_XY = {"x": _COORD, "y": _COORD}
_BUTTON = {"type": "string", "enum": ["left", "middle", "right"]}
_DURATION = {"type": "number", "minimum": 0, "maximum": 10, "description": "Seconds."}
_SCROLL = {"type": "integer", "minimum": -1000, "maximum": 1000}
_TEXT = {"text": {"type": "string"}, "clear_existing": {"type": "boolean"}}
_SPACE = " Coordinates on the selected display range from 0 (top/left) to 1000 (bottom/right)."

TOOLS: dict[str, dict] = {
    "screenshot": _tool("Capture the selected display and cursor position." + _SPACE,
                        timeout=10, read_only=True),
    "mouse_click": _tool("Click or hold for duration." + _SPACE, _XY, timeout=20,
                         **_XY, button=_BUTTON, duration=_DURATION),
    "mouse_double_click": _tool("Double-click." + _SPACE, _XY, **_XY, button=_BUTTON),
    "mouse_hover": _tool("Move to a point over duration (default 0.2s)." + _SPACE, _XY,
                         timeout=20, **_XY, duration=_DURATION),
    "mouse_drag": _tool("Drag from start to end (default 0.5s)." + _SPACE,
                        ("start_x", "start_y", "end_x", "end_y"), timeout=20,
                        start_x=_COORD, start_y=_COORD, end_x=_COORD, end_y=_COORD,
                        button=_BUTTON, duration=_DURATION),
    "mouse_scroll": _tool("Scroll at the pointer. Positive y scrolls down, positive x right.",
                          scroll_x=_SCROLL, scroll_y=_SCROLL),
    "keyboard_type": _tool("Paste Unicode text into the focused field. clear_existing defaults to false.",
                           ("text",), **_TEXT),
    "keyboard_press": _tool("Press one key or a chord, e.g. ['enter'] or ['ctrl', 'c'].", ("keys",),
                            keys={"type": "array", "items": {"type": "string", "minLength": 1},
                                  "minItems": 1, "maxItems": 8}),
    "clear_text": _tool("Select all and delete in the focused field."),
    "click_and_type": _tool("Click, clear (default true), then paste optional Unicode text." + _SPACE,
                            _XY, **_XY, **_TEXT),
    "wait": _tool("Wait for the interface to update.", ("seconds",), timeout=40, read_only=True,
                  seconds={"type": "number", "minimum": 0, "maximum": 30}),
    "task_complete": _tool("Signal completion of the computer-use task.", ("summary", "success"),
                           timeout=5, summary={"type": "string"}, success={"type": "boolean"}),
}


def _validate(name, args, config):
    if name not in TOOLS or not isinstance(args, dict) or not isinstance(config, dict):
        raise ValueError("Invalid tool, arguments or settings")
    schema = TOOLS[name]["input_schema"]
    if set(schema["required"]) - args.keys():
        raise ValueError(f"Missing arguments for {name}")
    if args.keys() - schema["properties"].keys():
        raise ValueError(f"Unexpected arguments for {name}")
    for key, value in args.items():
        spec = schema["properties"][key]
        kind = spec["type"]
        if kind in ("integer", "number"):
            valid = (type(value) is int or (kind == "number" and type(value) is float))
            valid = valid and spec["minimum"] <= value <= spec["maximum"]
        elif kind == "array":
            valid = (isinstance(value, list) and spec["minItems"] <= len(value) <= spec["maxItems"]
                     and all(isinstance(k, str) and k for k in value))
        elif kind == "boolean":
            valid = isinstance(value, bool)
        else:
            valid = isinstance(value, str) and ("enum" not in spec or value in spec["enum"])
        if not valid:
            raise ValueError(f"Invalid {key}")
    for key, low, high in (("monitor", 0, math.inf), ("quality", 40, 95),
                           ("max_width", 640, 3840), ("delay_ms", 0, 3000)):
        if key in config and (type(config[key]) is not int or not low <= config[key] <= high):
            raise ValueError(f"Invalid {key}")
    for key in ("after_action", "mark_cursor"):
        if key in config and not isinstance(config[key], bool):
            raise ValueError(f"Invalid {key}")
    if config.get("format", "jpeg") not in ("jpeg", "png"):
        raise ValueError("Invalid format")


@contextmanager
def _physical_pixels():
    # PyAutoGUI can set process-wide system DPI awareness at import time. Use the
    # same per-monitor thread context for MSS and input even in an existing host.
    if sys.platform != "win32":
        yield
        return
    import ctypes

    set_dpi = getattr(ctypes.windll.user32, "SetThreadDpiAwarenessContext", None)
    if set_dpi is None:  # Older Windows: initialize MSS before importing PyAutoGUI.
        yield
        return
    set_dpi.argtypes = [ctypes.c_void_p]
    set_dpi.restype = ctypes.c_void_p
    previous = set_dpi(-4) or set_dpi(-3)  # Per-monitor v2 / v1
    if not previous:
        raise OSError("Cannot switch to per-monitor physical coordinates")
    try:
        yield
    finally:
        set_dpi(previous)


def _monitors(sct):
    screens = sct.monitors[1:]  # Entry zero is the virtual desktop union.
    if not screens:
        raise ValueError("No connected display")
    primary = next((m for m in screens if m.get("is_primary")), None)
    if primary is None:
        primary = next((m for m in screens if m["left"] == m["top"] == 0), screens[0])
    return [(i, m, m is primary) for i, m in enumerate(screens, 1)]


def displays() -> list[dict]:
    import mss

    with _physical_pixels(), mss.mss() as sct:
        return [{"id": i, "width": m["width"], "height": m["height"], "primary": primary}
                for i, m, primary in _monitors(sct)]


def _select(sct, monitor):
    for i, m, primary in _monitors(sct):
        if i == monitor or (monitor == 0 and primary):
            return i, m
    raise ValueError(f"Display {monitor} is unavailable")


def _point(m, args, prefix=""):
    return (m["left"] + round(args[prefix + "x"] * (m["width"] - 1) / 1000),
            m["top"] + round(args[prefix + "y"] * (m["height"] - 1) / 1000))


def _cursor(gui, m):
    x, y = gui.position()
    dx, dy = x - m["left"], y - m["top"]
    w, h = m["width"], m["height"]
    inside = 0 <= dx < w and 0 <= dy < h
    return {"mouse_x": x, "mouse_y": y, "screen_w": w, "screen_h": h,
            "screen_left": m["left"], "screen_top": m["top"],
            "mouse_norm_x": round(dx * 1000 / max(1, w - 1)) if inside else None,
            "mouse_norm_y": round(dy * 1000 / max(1, h - 1)) if inside else None}


def _encode(raw, cursor, config):
    from PIL import Image, ImageDraw

    image = Image.frombytes("RGB", raw.size, raw.rgb)
    width = config.get("max_width", 1600)
    if image.width > width:
        height = max(1, round(image.height * width / image.width))
        image = image.resize((width, height), Image.Resampling.LANCZOS)
    if config.get("mark_cursor", True) and cursor["mouse_norm_x"] is not None:
        x = cursor["mouse_x"] - cursor["screen_left"]
        y = cursor["mouse_y"] - cursor["screen_top"]
        x = round(x * (image.width - 1) / max(1, cursor["screen_w"] - 1))
        y = round(y * (image.height - 1) / max(1, cursor["screen_h"] - 1))
        ImageDraw.Draw(image).ellipse((x - 8, y - 8, x + 8, y + 8), fill="red", outline="white", width=2)
    fmt = config.get("format", "jpeg")
    buffer = io.BytesIO()
    image.save(buffer, format=fmt, quality=config.get("quality", 80))
    attachment = {"name": "screenshot.jpg" if fmt == "jpeg" else "screenshot.png",
                  "mime_type": "image/" + fmt, "base64": base64.b64encode(buffer.getvalue()).decode("ascii")}
    return attachment, image.size


async def _move(gui, target, duration, button=None):
    # A blocking moveTo(duration=...) would prevent cancellation during a drag.
    start = gui.position()
    steps = max(1, math.ceil(duration * 30))
    for i in range(1, steps + 1):
        if duration:
            await asyncio.sleep(duration / steps)
        x, y = (a + round((b - a) * i / steps) for a, b in zip(start, target))
        if button and sys.platform == "darwin":
            gui.dragTo(x, y, button=button, mouseDownUp=False, _pause=False)
        else:
            gui.moveTo(x, y, _pause=False)


async def _hold(gui, start, button, duration, end=None):
    gui.moveTo(*start, _pause=False)
    gui.mouseDown(button=button, _pause=False)
    try:
        if end is None:
            await asyncio.sleep(duration)
        else:
            await _move(gui, end, duration, button)
    finally:
        try:
            gui.mouseUp(button=button, _pause=False)
        except gui.FailSafeException:
            # A corner stop also blocks public mouseUp. Release only the held
            # button at the current location and propagate the original stop.
            gui.platformModule._mouseUp(*gui.position(), button)
            raise


def _clear(gui):
    gui.hotkey("command" if sys.platform == "darwin" else "ctrl", "a")
    gui.press("delete")


async def _type(gui, text, clear):
    if not text:
        if clear:
            _clear(gui)
        return
    import pyperclip

    if sys.platform == "win32":
        import ctypes

        user32 = ctypes.windll.user32
        # pyperclip can only restore text. Leave images and file lists alone.
        if user32.CountClipboardFormats() and not user32.IsClipboardFormatAvailable(13):  # CF_UNICODETEXT
            raise ValueError("Clipboard contains non-text data. Clear it before pasting.")
    previous = pyperclip.paste()
    try:
        pyperclip.copy(text)
        if clear:
            _clear(gui)
        gui.hotkey("command" if sys.platform == "darwin" else "ctrl", "v")
        await asyncio.sleep(0.12)  # Allow the target to consume the clipboard.
    finally:
        if pyperclip.paste() == text:  # Preserve a newer copy made by the user.
            pyperclip.copy(previous)


async def _action(gui, m, name, args):
    button = args.get("button", "left")
    if name == "mouse_drag":
        start, end = _point(m, args, "start_"), _point(m, args, "end_")
        await _hold(gui, start, button, args.get("duration", 0.5), end)
        return {"result": f"Dragged from {start} to {end} with {button}.",
                "start_x": start[0], "start_y": start[1], "end_x": end[0], "end_y": end[1]}
    if name == "mouse_scroll":
        dx, dy = args.get("scroll_x", 0), args.get("scroll_y", 0)
        if _cursor(gui, m)["mouse_norm_x"] is None:
            raise ValueError("Move the pointer onto the selected display before scrolling")
        if dy:
            gui.scroll(-dy)
        if dx and sys.platform == "win32":
            # PyAutoGUI 0.9.54 sends a vertical event for hscroll on Windows.
            import ctypes

            gui.failSafeCheck()
            ctypes.windll.user32.mouse_event(0x1000, 0, 0, dx, 0)  # MOUSEEVENTF_HWHEEL
        elif dx:
            gui.hscroll(dx)
        return {"result": f"Scrolled x={dx}, y={dy}.", "scroll_x": dx, "scroll_y": dy}
    if name == "keyboard_press":
        keys = args["keys"]
        if len(keys) == 1:
            gui.press(keys[0])
        else:
            gui.hotkey(*keys)
        return {"result": f"Pressed {'+'.join(keys)}.", "keys": keys}
    if name == "clear_text":
        _clear(gui)
        return {"result": "Text cleared."}
    text = args.get("text", "")
    if name == "keyboard_type":
        await _type(gui, text, args.get("clear_existing", False))
        return {"result": f"Typed {len(text)} characters.", "length": len(text)}
    x, y = _point(m, args)
    if name == "mouse_hover":
        await _move(gui, (x, y), args.get("duration", 0.2))
        return {"result": f"Hovered at ({x}, {y}).", "x": x, "y": y}
    if name == "click_and_type":
        gui.click(x=x, y=y)
        await asyncio.sleep(0.15)
        clear = args.get("clear_existing", True)
        await _type(gui, text, clear)
        return {"result": f"Clicked ({x}, {y}) and typed {len(text)} characters.",
                "x": x, "y": y, "length": len(text), "cleared": clear}
    if name == "mouse_double_click":
        gui.doubleClick(x=x, y=y, button=button)
        verb = "Double-clicked"
    elif name == "mouse_click":
        if args.get("duration"):
            await _hold(gui, (x, y), button, args["duration"])
        else:
            gui.click(x=x, y=y, button=button)
        verb = "Clicked"
    else:
        raise ValueError("Unsupported action")
    return {"result": f"{verb} at ({x}, {y}) with {button}.", "x": x, "y": y, "button": button}


async def execute(name: str, args: dict, config: dict) -> dict:
    """Execute one already-authorized action on a single-concurrency worker."""
    data = {}
    try:
        _validate(name, args, config)
        config = dict(config)
        if name == "task_complete":
            status = "completed" if args["success"] else "failed"
            return {"ok": True, "data": {"result": f"Task {status}: {args['summary']}",
                    "task_complete": True, "summary": args["summary"], "success": args["success"]}}
        capture = name == "screenshot" or config.get("after_action", True)
        if name == "wait":
            seconds = args["seconds"]
            await asyncio.sleep(seconds)
            data = {"result": f"Waited {seconds:g} seconds.", "seconds": seconds}
            if not capture:
                return {"ok": True, "data": data}

        import mss

        with _physical_pixels(), mss.mss() as sct:
            monitor, m = _select(sct, config.get("monitor", 0))
            import pyautogui as gui

            if name not in ("screenshot", "wait"):
                data = await _action(gui, m, name, args)
                await asyncio.sleep(config.get("delay_ms", 500) / 1000)
            if not capture:
                return {"ok": True, "data": data}
            cursor = _cursor(gui, m)
            raw = sct.grab(m)
        attachment, (w, h) = await asyncio.to_thread(_encode, raw, cursor, config)
        if name == "screenshot":
            location = ("outside this display" if cursor["mouse_norm_x"] is None else
                        f"at normalized ({cursor['mouse_norm_x']}, {cursor['mouse_norm_y']})")
            data["result"] = f"Display {monitor} ({m['width']}x{m['height']}), image {w}x{h}. Cursor {location}."
        data.update(cursor, monitor=monitor, image_w=w, image_h=h)
        return {"ok": True, "data": data, "attachments": [attachment]}
    except Exception as exc:
        error = str(exc) or type(exc).__name__
        if data:
            # Retrying a completed click or paste can duplicate a real action.
            data["result"] += f" Follow-up screenshot unavailable: {error}"
            return {"ok": True, "data": data}
        return {"ok": False, "error": error, "data": {"result": f"ERROR: {error}"}}
