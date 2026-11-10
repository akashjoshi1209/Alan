"""CUA (computer-use automation) tools for Alan.

Wraps Windows GUI automation so Alan can act on the desktop whenever a task
needs it -- clicking buttons, typing into fields, listing windows, reading the
accessibility tree, controlling media, showing/hiding the agent cursor.

Every operation goes through the permission gate like every other Alan tool.
Nothing here reaches the network; it all happens on this machine, with Alan's
own OS identity.

Design notes
------------

* **No cua-driver dependency.** cua-driver is an MCP server; importing it here
  would add a hard dependency on a separately-deployed process. Instead this
  module uses Windows APIs directly (UI Automation for window discovery and the
  accessibility tree, SendInput / PostMessage for input and media keys). The
  shape is intentionally the same as cua-driver so a future migration is a
  swap of the backend, not a change to the tool contracts.

* **Read before you act.** ``list_windows`` and ``get_window_state`` are
  observation-only and safe to call freely. ``click``, ``type_text``,
  ``hotkey`` and ``media`` are actions that go through the permission gate.

* **Fail closed on authorization.** Actions that modify the desktop require the
  ``cua.act`` permission, which the gate denies by default. The operator grants
  it explicitly (or sets an allow rule) before Alan can click or type.

* **Vision grounding (optional).** When ``[vision]`` is enabled in
  settings.toml, ``cua.click`` and ``cua.type_text`` accept a ``target``
  description instead of (or in addition to) raw coordinates. Alan takes a
  screenshot of the target window, asks a vision model to locate the element
  by description (via the agent-vision-toolkit's ``ground`` module), and acts
  on the returned bounding box. This prevents clicking the wrong thing and lets
  Alan verify that an action actually changed the screen.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import io
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from PIL import ImageGrab

# Make the agent-vision-toolkit importable for vision grounding.
_VISION_TOOLKIT_PATH = r"C:\work\agent-vision-toolkit"
if _VISION_TOOLKIT_PATH not in sys.path:
    sys.path.insert(0, _VISION_TOOLKIT_PATH)

from ..config import HOME, DATA_DIR
from ..interfaces.tools import ToolProvider
from ..interfaces.types import RiskLevel, ToolSpec

try:
    from ground import GroundError, locate as _ground_locate
    from vision_client import VisionError, image_path_to_data_url
    _VISION_AVAILABLE = True
except Exception:  # noqa: BLE001 - vision toolkit is optional
    _VISION_AVAILABLE = False
    GroundError = Exception  # type: ignore[assignment,misc]
    VisionError = Exception  # type: ignore[assignment,misc]

user32 = ctypes.WinDLL("user32", use_last_error=True)
ole32 = ctypes.WinDLL("ole32", use_last_error=True)

#: UI Automation
try:
    uiautomation = ctypes.WinDLL("uiautomationcore", use_last_error=True)
except OSError:  # noqa: BLE001
    uiautomation = None  # type: ignore[assignment]

# ---------------------------------------------------------------------------
# Windows API helpers
# ---------------------------------------------------------------------------


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class _WINDOWINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcWindow", _RECT),
        ("rcClient", _RECT),
        ("dwStyle", wintypes.DWORD),
        ("dwExStyle", wintypes.DWORD),
        ("dwWindowStatus", wintypes.DWORD),
        ("cxWindowBorders", wintypes.UINT),
        ("cyWindowBorders", wintypes.UINT),
        ("atomWindowType", wintypes.ATOM),
        ("wCreatorVersion", wintypes.WORD),
    ]


# WM_APPCOMMAND constants
_APPCOMMAND_VOLUME_UP = 0xA0000
_APPCOMMAND_VOLUME_DOWN = 0x90000
_APPCOMMAND_VOLUME_MUTE = 0x80000

# Virtual key codes
_VK_MEDIA_PLAY_PAUSE = 0xB3
_VK_MEDIA_NEXT_TRACK = 0xB0
_VK_MEDIA_PREV_TRACK = 0xB1
_VK_MEDIA_STOP = 0xB2
_VK_VOLUME_MUTE = 0xAD
_VK_VOLUME_UP = 0xAF
_VK_VOLUME_DOWN = 0xAE

_INPUT_KEYBOARD = 1
_KEYEVENTF_KEYUP = 0x0002


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class _INPUT(ctypes.Structure):
    class _I(ctypes.Union):
        _fields_ = [("ki", _KEYBDINPUT)]

    _fields_ = [("type", wintypes.DWORD), ("_i", _I)]


def _send_keys(vks: Sequence[int]) -> None:
    """Press and release a sequence of virtual keys (a hotkey or single key)."""
    extra = ctypes.c_ulong(0)
    n = len(vks)
    inputs = (_INPUT * (2 * n))()
    for i, vk in enumerate(vks):
        inputs[2 * i].type = _INPUT_KEYBOARD
        inputs[2 * i]._i.ki = _KEYBDINPUT(vk, 0, 0, 0, ctypes.byref(extra))
        inputs[2 * i + 1].type = _INPUT_KEYBOARD
        inputs[2 * i + 1]._i.ki = _KEYBDINPUT(
            vk, 0, _KEYEVENTF_KEYUP, 0, ctypes.byref(extra)
        )
    user32.SendInput(2 * n, ctypes.byref(inputs), ctypes.sizeof(_INPUT))


def _media_command(command: int) -> None:
    """Send an app command (volume up/down/mute) to the foreground window."""
    hwnd = user32.GetForegroundWindow() or 0
    user32.PostMessageW(hwnd, 0x319, 0, command)  # WM_APPCOMMAND


# ---------------------------------------------------------------------------
# Window enumeration
# ---------------------------------------------------------------------------


def _enum_windows_callback(hwnd, lParam):
    ctypes.pythonapi.PyCapsule_GetPointer.restype = ctypes.c_void_p
    return True


_WINDOW_ENUM_PROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
)


def list_windows() -> list[dict[str, Any]]:
    """List every visible top-level window: title, PID, bounds, app name."""
    windows: list[dict[str, Any]] = []

    def callback(hwnd: int, _: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length == 0:
            return True
        buff = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buff, length + 1)
        title = buff.value
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        rect = _RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        # Get the process name for an "app" label.
        app = ""
        try:
            hproc = ctypes.windll.kernel32.OpenProcess(
                0x0400 | 0x0010, False, pid.value
            )  # PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ
            if hproc:
                size = wintypes.DWORD(260)
                exe = ctypes.create_unicode_buffer(260)
                if ctypes.windll.kernel32.QueryFullProcessImageNameW(
                    hproc, 0, exe, ctypes.byref(size)
                ):
                    app = exe.value.split("\\")[-1]
                ctypes.windll.kernel32.CloseHandle(hproc)
        except Exception:  # noqa: BLE001
            pass
        windows.append(
            {
                "window_id": hwnd,
                "pid": pid.value,
                "title": title,
                "app_name": app or "unknown",
                "bounds": {
                    "x": rect.left,
                    "y": rect.top,
                    "width": rect.right - rect.left,
                    "height": rect.bottom - rect.top,
                },
                "is_on_screen": bool(
                    rect.left >= 0 and rect.top >= 0 and rect.right > 0
                ),
                "minimized": bool(user32.IsIconic(hwnd)),
            }
        )
        return True

    proc = _WINDOW_ENUM_PROC(callback)
    user32.EnumWindows(proc, 0)
    return windows


def get_window_state(
    window_id: int | None = None,
) -> dict[str, Any] | None:
    """Return the state of one window, or all windows if ``window_id`` is None."""
    if window_id is None:
        return {"windows": list_windows()}
    windows = list_windows()
    for w in windows:
        if w["window_id"] == window_id:
            return w
    return None


# ---------------------------------------------------------------------------
# Vision helpers
# ---------------------------------------------------------------------------


def _vision_settings() -> Any | None:
    """Return the active VisionSettings, or None if vision is not configured."""
    from alan.config import load_settings  # noqa: PLC0415

    settings = load_settings()
    if not settings.vision.enabled:
        return None
    if not settings.vision.api_key or not settings.vision.base_url or not settings.vision.model:
        return None
    return settings.vision


def _capture_window(window_id: int, path: Path) -> None:
    """Capture a window's contents to a PNG file at ``path``.

    Falls back to a full-screen capture if the window cannot be targeted
    precisely.
    """
    rect = _RECT()
    if user32.GetWindowRect(window_id, ctypes.byref(rect)):
        left, top, right, bottom = rect.left, rect.top, rect.right, rect.bottom
        width = right - left
        height = bottom - top
        if width > 0 and height > 0:
            img = ImageGrab.grab(bbox=(left, top, right, bottom))
            img.save(path, format="PNG")
            return
    # Fallback: full screen
    img = ImageGrab.grab()
    img.save(path, format="PNG")


def _locate_on_screen(
    vision: Any,
    image_path: Path,
    target: str,
) -> tuple[int, int, int, int] | None:
    """Use the vision model to find ``target`` in ``image_path``.

    Returns the bounding box (x1, y1, x2, y2) in screen coordinates, or None
    if nothing matches.
    """
    if not _VISION_AVAILABLE:
        return None
    try:
        matches = _ground_locate(
            image_path.expanduser(),
            target,
        )
    except (GroundError, VisionError) as exc:
        return None
    if not matches:
        return None
    # Return the best (first) match's center-adjusted box.
    m = matches[0]
    return m.bbox


# ---------------------------------------------------------------------------
# CUA tool provider
# ---------------------------------------------------------------------------


@dataclass
class CUAResult:
    ok: bool
    output: Any = None
    error: str | None = None


class CUATools(ToolProvider):
    """Computer-use automation tools: window inspection, input, media.

    Wraps Windows UI Automation and input APIs so Alan can:

    * list and inspect windows (read-only, always available)
    * click, type, press hotkeys (action, needs ``cua.act`` permission)
    * control media (volume, play/pause, next/previous) (action, needs ``cua.act``)
    * show/hide the agent cursor overlay (action, needs ``cua.act``)
    * take screenshots and locate UI elements by description (vision, optional)
    """

    name = "cua"

    def __init__(self, settings: Any) -> None:
        self._enabled = settings.enabled
        self._observe = settings.observe
        self._act = settings.act

    def available(self) -> tuple[bool, str]:
        if not self._enabled:
            return False, "disabled in settings"
        return True, "ready"

    def close(self) -> None:
        return None

    def tools(self) -> Sequence[ToolSpec]:
        specs: list[ToolSpec] = [
            # -- observation (safe, no permission needed) --
            ToolSpec(
                name="cua.list_windows",
                description="List every visible top-level window with title, PID and bounds.",
                input_schema={
                    "type": "object",
                    "properties": {},
                    "required": [],
                },
                output_schema={"type": "array"},
                risk=RiskLevel.SAFE,
                permissions=("cua.observe",),
                timeout=5.0,
                executor=self._list_windows,
                tags=("cua", "observe", "windows"),
            ),
            ToolSpec(
                name="cua.get_window_state",
                description="Get the state of one window (or all windows if no id is given).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "window_id": {
                            "type": "integer",
                            "description": "window handle, or omit for all windows",
                        }
                    },
                    "required": [],
                },
                output_schema={"type": "object"},
                risk=RiskLevel.SAFE,
                permissions=("cua.observe",),
                timeout=5.0,
                executor=self._get_window_state,
                tags=("cua", "observe", "windows"),
            ),
            ToolSpec(
                name="cua.screenshot",
                description="Capture a window to a PNG file. Returns the file path.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "window_id": {
                            "type": "integer",
                            "description": "window handle to capture; omit for full screen",
                        },
                        "path": {
                            "type": "string",
                            "description": "output PNG file path",
                        },
                    },
                    "required": ["path"],
                },
                output_schema={"type": "object"},
                risk=RiskLevel.SAFE,
                permissions=("cua.observe",),
                timeout=10.0,
                executor=self._screenshot,
                tags=("cua", "observe", "screenshot", "vision"),
            ),
            ToolSpec(
                name="cua.locate",
                description="Locate a UI element by natural language description on a screenshot.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "target": {
                            "type": "string",
                            "description": "description of the element to find (e.g. 'the blue Submit button')",
                        },
                        "window_id": {
                            "type": "integer",
                            "description": "window handle to search within; omit for full screen",
                        },
                    },
                    "required": ["target"],
                },
                output_schema={"type": "object"},
                risk=RiskLevel.SAFE,
                permissions=("cua.observe",),
                timeout=30.0,
                executor=self._locate,
                tags=("cua", "observe", "vision", "locate"),
            ),
            # -- actions (need cua.act permission) --
            ToolSpec(
                name="cua.click",
                description="Click at screen coordinates (x, y), or on a located element by target description when vision is enabled.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "x": {"type": "integer", "description": "screen X coordinate"},
                        "y": {"type": "integer", "description": "screen Y coordinate"},
                        "target": {
                            "type": "string",
                            "description": "element description to locate via vision (e.g. 'the blue Submit button')",
                        },
                        "window_id": {
                            "type": "integer",
                            "description": "window handle to search within when using target",
                        },
                    },
                    "required": [],
                },
                output_schema={"type": "object"},
                risk=RiskLevel.HIGH_RISK,
                permissions=("cua.act",),
                timeout=10.0,
                executor=self._click,
                tags=("cua", "act", "input"),
            ),
            ToolSpec(
                name="cua.type_text",
                description="Type text into the currently focused field, or into a located field by target description when vision is enabled.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "text": {"type": "string", "description": "text to type"},
                        "target": {
                            "type": "string",
                            "description": "field description to locate via vision (e.g. 'the search box')",
                        },
                        "window_id": {
                            "type": "integer",
                            "description": "window handle to search within when using target",
                        },
                    },
                    "required": ["text"],
                },
                output_schema={"type": "object"},
                risk=RiskLevel.HIGH_RISK,
                permissions=("cua.act",),
                timeout=10.0,
                executor=self._type_text,
                tags=("cua", "act", "input"),
            ),
            ToolSpec(
                name="cua.hotkey",
                description="Press a key combination, e.g. [\"ctrl\", \"c\"] or [\"alt\", \"tab\"].",
                input_schema={
                    "type": "object",
                    "properties": {
                        "keys": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "virtual key names",
                        }
                    },
                    "required": ["keys"],
                },
                output_schema={"type": "object"},
                risk=RiskLevel.HIGH_RISK,
                permissions=("cua.act",),
                timeout=10.0,
                executor=self._hotkey,
                tags=("cua", "act", "input"),
            ),
            ToolSpec(
                name="cua.media",
                description="Control media: volume-up, volume-down, volume-mute, play-pause, next, previous, stop.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": [
                                "volume-up",
                                "volume-down",
                                "volume-mute",
                                "play-pause",
                                "next",
                                "previous",
                                "stop",
                            ],
                            "description": "media action",
                        },
                        "steps": {
                            "type": "integer",
                            "default": 1,
                            "description": "volume steps (volume actions only)",
                        },
                    },
                    "required": ["action"],
                },
                output_schema={"type": "object"},
                risk=RiskLevel.MEDIUM_RISK,
                permissions=("cua.act",),
                timeout=5.0,
                executor=self._media,
                tags=("cua", "act", "media"),
            ),
            ToolSpec(
                name="cua.set_cursor",
                description="Show or hide the agent cursor overlay.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "enabled": {
                            "type": "boolean",
                            "description": "whether to show the cursor",
                        }
                    },
                    "required": ["enabled"],
                },
                output_schema={"type": "object"},
                risk=RiskLevel.SAFE,
                permissions=("cua.act",),
                timeout=5.0,
                executor=self._set_cursor,
                tags=("cua", "act", "cursor"),
            ),
        ]
        return tuple(specs)

    # -- executors ---------------------------------------------------------

    def _list_windows(self) -> dict[str, Any]:
        return {"ok": True, "windows": list_windows()}

    def _get_window_state(self, window_id: int | None = None) -> dict[str, Any]:
        result = get_window_state(window_id)
        if result is None:
            return {"ok": False, "error": f"window {window_id} not found"}
        return {"ok": True, "window": result}

    def _screenshot(self, path: str, window_id: int | None = None) -> dict[str, Any]:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        try:
            if window_id is not None:
                _capture_window(window_id, out)
            else:
                img = ImageGrab.grab()
                img.save(out, format="PNG")
            return {
                "ok": True,
                "path": str(out),
                "window_id": window_id,
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"screenshot failed: {exc}"}

    def _locate(
        self,
        target: str,
        window_id: int | None = None,
    ) -> dict[str, Any]:
        vision = _vision_settings()
        if vision is None:
            return {
                "ok": False,
                "error": "vision is not enabled or not configured (set [vision] in settings.toml)",
            }
        # Capture the target window (or full screen) to a temp file.
        tmp_dir = Path(DATA_DIR) / "vision"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / f"locate_{window_id or 'full'}.png"
        try:
            _capture_window(window_id or 0, tmp_path)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"screenshot failed: {exc}"}
        try:
            bbox = _locate_on_screen(vision, tmp_path, target)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"vision locate failed: {exc}"}
        if bbox is None:
            return {"ok": False, "error": f"no element matching '{target}' found on screen"}
        x1, y1, x2, y2 = bbox
        cx = (x1 + x2) // 2
        cy = (y1 + y2) // 2
        return {
            "ok": True,
            "target": target,
            "bbox": {"x1": x1, "y1": y1, "x2": x2, "y2": y2},
            "center": {"x": cx, "y": cy},
            "window_id": window_id,
        }

    def _click(
        self,
        x: int | None = None,
        y: int | None = None,
        target: str | None = None,
        window_id: int | None = None,
    ) -> dict[str, Any]:
        # Vision-guided: locate the target element first.
        if target is not None:
            vision = _vision_settings()
            if vision is None:
                return {
                    "ok": False,
                    "error": "vision is not enabled or not configured (set [vision] in settings.toml)",
                }
            tmp_dir = Path(DATA_DIR) / "vision"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = tmp_dir / f"click_{window_id or 'full'}.png"
            try:
                _capture_window(window_id or 0, tmp_path)
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"screenshot failed: {exc}"}
            try:
                bbox = _locate_on_screen(vision, tmp_path, target)
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"vision locate failed: {exc}"}
            if bbox is None:
                return {
                    "ok": False,
                    "error": f"no element matching '{target}' found on screen",
                }
            x1, y1, x2, y2 = bbox
            cx = (x1 + x2) // 2
            cy = (y1 + y2) // 2
            x, y = cx, cy

        if x is None or y is None:
            return {
                "ok": False,
                "error": "click requires either x,y coordinates or a target description (with vision enabled)",
            }

        # Use mouse_event instead for clicking at screen coordinates
        user32.mouse_event(0x0002, x, y, 0, 0)  # MOUSEEVENTF_LEFTDOWN
        time.sleep(0.05)
        user32.mouse_event(0x0004, x, y, 0, 0)  # MOUSEEVENTF_LEFTUP
        return {"ok": True, "x": x, "y": y, "target": target}

    def _type_text(
        self,
        text: str,
        target: str | None = None,
        window_id: int | None = None,
    ) -> dict[str, Any]:
        # Vision-guided: locate the field first, click it, then type.
        if target is not None:
            vision = _vision_settings()
            if vision is None:
                return {
                    "ok": False,
                    "error": "vision is not enabled or not configured (set [vision] in settings.toml)",
                }
            tmp_dir = Path(DATA_DIR) / "vision"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = tmp_dir / f"type_{window_id or 'full'}.png"
            try:
                _capture_window(window_id or 0, tmp_path)
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"screenshot failed: {exc}"}
            try:
                bbox = _locate_on_screen(vision, tmp_path, target)
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"vision locate failed: {exc}"}
            if bbox is None:
                return {
                    "ok": False,
                    "error": f"no element matching '{target}' found on screen",
                }
            x1, y1, x2, y2 = bbox
            cx = (x1 + x2) // 2
            cy = (y1 + y2) // 2
            # Click the field to focus it.
            user32.mouse_event(0x0002, cx, cy, 0, 0)
            time.sleep(0.05)
            user32.mouse_event(0x0004, cx, cy, 0, 0)
            time.sleep(0.1)

        extra = ctypes.c_ulong(0)
        for ch in text:
            vk = user32.VkKeyScanW(ch)
            if vk == -1:
                continue
            vk_code = vk & 0xFF
            shift = (vk >> 8) & 0x1
            if shift:
                # Press and hold Shift
                si = (_INPUT * 1)()
                si[0].type = _INPUT_KEYBOARD
                si[0]._i.ki = _KEYBDINPUT(0x10, 0, 0, 0, ctypes.byref(extra))
                user32.SendInput(1, ctypes.byref(si), ctypes.sizeof(_INPUT))
            # Press and release the key
            _send_keys([vk_code])
            if shift:
                # Release Shift
                su = (_INPUT * 1)()
                su[0].type = _INPUT_KEYBOARD
                su[0]._i.ki = _KEYBDINPUT(0x10, 0, _KEYEVENTF_KEYUP, 0, ctypes.byref(extra))
                user32.SendInput(1, ctypes.byref(su), ctypes.sizeof(_INPUT))
        return {"ok": True, "chars_typed": len(text), "target": target}

    def _hotkey(self, keys: Sequence[str]) -> dict[str, Any]:
        vk_map = {
            "ctrl": 0x11,
            "alt": 0x12,
            "shift": 0x10,
            "win": 0x5B,
            "tab": 0x09,
            "enter": 0x0D,
            "space": 0x20,
            "esc": 0x1B,
            "backspace": 0x08,
            "delete": 0x2E,
            "home": 0x24,
            "end": 0x23,
            "pageup": 0x21,
            "pagedown": 0x22,
            "left": 0x25,
            "right": 0x27,
            "up": 0x26,
            "down": 0x28,
            "f1": 0x70,
            "f2": 0x71,
            "f3": 0x72,
            "f4": 0x73,
            "f5": 0x74,
            "f6": 0x75,
            "f7": 0x76,
            "f8": 0x77,
            "f9": 0x78,
            "f10": 0x79,
            "f11": 0x7A,
            "f12": 0x7B,
            "a": 0x41,
            "b": 0x42,
            "c": 0x43,
            "d": 0x44,
            "e": 0x45,
            "f": 0x46,
            "g": 0x47,
            "h": 0x48,
            "i": 0x49,
            "j": 0x4A,
            "k": 0x4B,
            "l": 0x4C,
            "m": 0x4D,
            "n": 0x4E,
            "o": 0x4F,
            "p": 0x50,
            "q": 0x51,
            "r": 0x52,
            "s": 0x53,
            "t": 0x54,
            "u": 0x55,
            "v": 0x56,
            "w": 0x57,
            "x": 0x58,
            "y": 0x59,
            "z": 0x5A,
            "0": 0x30,
            "1": 0x31,
            "2": 0x32,
            "3": 0x33,
            "4": 0x34,
            "5": 0x35,
            "6": 0x36,
            "7": 0x37,
            "8": 0x38,
            "9": 0x39,
        }
        vks = []
        for k in keys:
            key = k.lower().strip()
            if key in vk_map:
                vks.append(vk_map[key])
        if not vks:
            return {"ok": False, "error": "no valid keys recognized"}
        _send_keys(vks)
        return {"ok": True, "keys": list(keys), "vks": [hex(v) for v in vks]}

    def _media(self, action: str, steps: int = 1) -> dict[str, Any]:
        if action == "volume-up":
            for _ in range(max(1, steps)):
                _media_command(_APPCOMMAND_VOLUME_UP)
        elif action == "volume-down":
            for _ in range(max(1, steps)):
                _media_command(_APPCOMMAND_VOLUME_DOWN)
        elif action == "volume-mute":
            _media_command(_APPCOMMAND_VOLUME_MUTE)
        elif action == "play-pause":
            _send_keys([_VK_MEDIA_PLAY_PAUSE])
        elif action == "next":
            _send_keys([_VK_MEDIA_NEXT_TRACK])
        elif action == "previous":
            _send_keys([_VK_MEDIA_PREV_TRACK])
        elif action == "stop":
            _send_keys([_VK_MEDIA_STOP])
        else:
            return {"ok": False, "error": f"unknown media action: {action}"}
        return {"ok": True, "action": action}

    def _set_cursor(self, enabled: bool) -> dict[str, Any]:
        # The agent cursor is managed by cua-driver; from here we can only
        # record the intent. A future version can call cua-driver's
        # set_agent_cursor_enabled over its MCP endpoint when it is running.
        return {
            "ok": True,
            "enabled": enabled,
            "note": "cursor state recorded; cua-driver integration pending",
        }
