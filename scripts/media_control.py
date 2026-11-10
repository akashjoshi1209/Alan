"""Cross-application automation for Alan.

Controls system volume and media keys (play/pause, next, previous) so Alan
can coordinate with whatever media is playing outside the browser sidecar.

Uses Windows APIs directly (no cua-driver authorization needed):
* WM_APPCOMMAND for volume up/down/mute
* SendInput for media key presses
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
from typing import Any

user32 = ctypes.WinDLL("user32", use_last_error=True)

# WM_APPCOMMAND command constants (from Winuser.h)
APPCOMMAND_VOLUME_UP = 0xA0000
APPCOMMAND_VOLUME_DOWN = 0x90000
APPCOMMAND_VOLUME_MUTE = 0x80000

# Virtual key codes for media keys
VK_MEDIA_PLAY_PAUSE = 0xB3
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_STOP = 0xB2

# SendInput flags
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class INPUT(ctypes.Structure):
    class _I(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT)]

    _fields_ = [("type", wintypes.DWORD), ("_i", _I)]


def _send_media_key(vk: int) -> None:
    """Press and release a media key via SendInput."""
    inputs = (INPUT * 2)()
    inputs[0].type = INPUT_KEYBOARD
    inputs[0]._i.ki = KEYBDINPUT(vk, 0, 0, 0, None)
    inputs[1].type = INPUT_KEYBOARD
    inputs[1]._i.ki = KEYBDINPUT(vk, 0, KEYEVENTF_KEYUP, 0, None)
    user32.SendInput(2, ctypes.byref(inputs), ctypes.sizeof(INPUT))


def volume_up(steps: int = 1) -> bool:
    """Increase system volume. ``steps`` is the number of increment presses."""
    hwnd = user32.GetForegroundWindow() or 0
    for _ in range(max(1, steps)):
        user32.PostMessageW(hwnd, 0x319, 0, APPCOMMAND_VOLUME_UP)  # WM_APPCOMMAND
    return True


def volume_down(steps: int = 1) -> bool:
    """Decrease system volume."""
    hwnd = user32.GetForegroundWindow() or 0
    for _ in range(max(1, steps)):
        user32.PostMessageW(hwnd, 0x319, 0, APPCOMMAND_VOLUME_DOWN)
    return True


def volume_mute() -> bool:
    """Toggle system mute."""
    hwnd = user32.GetForegroundWindow() or 0
    user32.PostMessageW(hwnd, 0x319, 0, APPCOMMAND_VOLUME_MUTE)
    return True


def media_play_pause() -> bool:
    """Send media play/pause key."""
    _send_media_key(VK_MEDIA_PLAY_PAUSE)
    return True


def media_next() -> bool:
    """Send media next track key."""
    _send_media_key(VK_MEDIA_NEXT_TRACK)
    return True


def media_previous() -> bool:
    """Send media previous track key."""
    _send_media_key(VK_MEDIA_PREV_TRACK)
    return True


def media_stop() -> bool:
    """Send media stop key."""
    _send_media_key(VK_MEDIA_STOP)
    return True


if __name__ == "__main__":
    import sys

    action = sys.argv[1] if len(sys.argv) > 1 else "status"
    actions = {
        "volume-up": lambda: volume_up(),
        "volume-down": lambda: volume_down(),
        "volume-mute": volume_mute,
        "play-pause": media_play_pause,
        "next": media_next,
        "previous": media_previous,
        "stop": media_stop,
    }
    if action in actions:
        ok = actions[action]()
        print(f"{action}: {'ok' if ok else 'failed'}")
    else:
        print(f"Unknown action: {action}")
        print(f"Available: {', '.join(sorted(actions))}")
