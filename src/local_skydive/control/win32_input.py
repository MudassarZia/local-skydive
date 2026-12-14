"""Native Win32 SendInput controller (mouse, smooth motion, clicks, scroll, Unicode typing, hotkeys).

All synthetic input goes through Win32 `SendInput`, which sets `LLMHF_INJECTED` / `LLKHF_INJECTED`
so our low-level human-override monitor cleanly distinguishes AI actions from physical user input.
"""

from __future__ import annotations

import ctypes
import math
import time
from collections.abc import Callable
from ctypes import wintypes

from local_skydive.config import ControlConfig
from local_skydive.vision.coordinates import CoordinateMapper

user32 = ctypes.windll.user32

# Input type constants
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

# Mouse event flags
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x01000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

# Keyboard event flags
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

WHEEL_DELTA = 120

# Common Windows Virtual-Key codes
VK_MAP: dict[str, int] = {
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "menu": 0x12,
    "pause": 0x13,
    "capslock": 0x14,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pgup": 0x21,
    "pagedown": 0x22,
    "pgdn": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "printscreen": 0x2C,
    "insert": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "win": 0x5B,
    "lwin": 0x5B,
    "super": 0x5B,
    "cmd": 0x5B,
    "rwin": 0x5C,
    "apps": 0x5D,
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
    "minus": 0xBD,
    "equal": 0xBB,
    "plus": 0xBB,
    "comma": 0xBC,
    "period": 0xBE,
    "slash": 0xBF,
    "semicolon": 0xBA,
    "quote": 0xDE,
    "bracketleft": 0xDB,
    "bracketright": 0xDD,
    "backslash": 0xDC,
    "grave": 0xC0,
}

EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C, 0x5D}

ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _anonymous_ = ("_union",)
    _fields_ = [
        ("type", wintypes.DWORD),
        ("_union", _INPUT_UNION),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


def enable_per_monitor_dpi_awareness() -> None:
    """Enable Per-Monitor V2 DPI awareness so 5120x2160 coordinates are always physical pixels."""
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass


def get_cursor_position() -> tuple[int, int]:
    pt = POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def resolve_vk(key: str) -> int:
    """Resolve a human-readable key name into a Windows Virtual-Key code."""
    k = key.strip().lower()
    if k in VK_MAP:
        return VK_MAP[k]
    if len(k) == 1:
        ch = k.upper()
        if "A" <= ch <= "Z" or "0" <= ch <= "9":
            return ord(ch)
        res = user32.VkKeyScanW(ord(k))
        if res != -1:
            return res & 0xFF
    raise ValueError(f"Unsupported key name: {key!r}")


def _send_inputs(inputs: list[INPUT]) -> int:
    if not inputs:
        return 0
    arr = (INPUT * len(inputs))(*inputs)
    return int(user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT)))


class Win32Controller:
    """High-speed, smooth, interruptible Windows mouse & keyboard executor."""

    def __init__(
        self,
        config: ControlConfig | None = None,
        abort_check: Callable[[], bool] | None = None,
        on_cursor_step: Callable[[int, int], None] | None = None,
    ) -> None:
        self.config = config or ControlConfig()
        self._abort_check = abort_check
        self._on_cursor_step = on_cursor_step

    def _aborted(self) -> bool:
        return bool(self._abort_check and self._abort_check())

    def move_to(self, px: int, py: int, mapper: CoordinateMapper, smooth: bool = True) -> None:
        if self._aborted():
            return
        if not smooth:
            self._jump_mouse(px, py, mapper)
            return

        start_x, start_y = get_cursor_position()
        dist = math.hypot(px - start_x, py - start_y)
        if dist < 4:
            self._jump_mouse(px, py, mapper)
            return

        # Compute crisp, Skydive-like smooth glide duration scaled by user pointer_speed
        base_duration = min(0.28, max(0.035, dist / 4200.0))
        duration = base_duration / max(0.3, self.config.pointer_speed)
        steps = max(4, min(28, int(duration / 0.008)))

        for i in range(1, steps + 1):
            if self._aborted():
                return
            t = i / steps
            # Cubic ease-out for natural pointer glide
            eased = 1.0 - (1.0 - t) ** 3
            cx = round(start_x + (px - start_x) * eased)
            cy = round(start_y + (py - start_y) * eased)
            self._jump_mouse(cx, cy, mapper)
            if self._on_cursor_step:
                self._on_cursor_step(cx, cy)
            time.sleep(duration / steps)

    def _jump_mouse(self, px: int, py: int, mapper: CoordinateMapper) -> None:
        abs_x, abs_y = mapper.screen_to_win32_absolute(px, py)
        inp = INPUT(
            type=INPUT_MOUSE,
            mi=MOUSEINPUT(
                dx=abs_x,
                dy=abs_y,
                mouseData=0,
                dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
                time=0,
                dwExtraInfo=0,
            ),
        )
        _send_inputs([inp])

    def click(
        self,
        px: int,
        py: int,
        mapper: CoordinateMapper,
        button: str = "left",
        clicks: int = 1,
    ) -> None:
        self.move_to(px, py, mapper, smooth=True)
        if self._aborted():
            return

        down_flag, up_flag = {
            "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
            "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
            "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
        }.get(button, (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP))

        for i in range(max(1, clicks)):
            if self._aborted():
                return
            _send_inputs(
                [
                    INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=down_flag)),
                    INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=up_flag)),
                ]
            )
            if i + 1 < clicks:
                time.sleep(0.045)

    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        mapper: CoordinateMapper,
        button: str = "left",
    ) -> None:
        self.move_to(x1, y1, mapper, smooth=True)
        if self._aborted():
            return
        down_flag, up_flag = (
            (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP)
            if button == "right"
            else (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP)
        )
        _send_inputs([INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=down_flag))])
        try:
            time.sleep(0.04)
            self.move_to(x2, y2, mapper, smooth=True)
            time.sleep(0.04)
        finally:
            _send_inputs([INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=up_flag))])

    def scroll(
        self,
        px: int | None,
        py: int | None,
        mapper: CoordinateMapper,
        delta_y: int = 0,
        delta_x: int = 0,
    ) -> None:
        if px is not None and py is not None:
            self.move_to(px, py, mapper, smooth=True)
        if self._aborted():
            return
        events: list[INPUT] = []
        if delta_y:
            events.append(
                INPUT(
                    type=INPUT_MOUSE,
                    mi=MOUSEINPUT(
                        mouseData=ctypes.c_uint32(int(delta_y) * WHEEL_DELTA).value,
                        dwFlags=MOUSEEVENTF_WHEEL,
                    ),
                )
            )
        if delta_x:
            events.append(
                INPUT(
                    type=INPUT_MOUSE,
                    mi=MOUSEINPUT(
                        mouseData=ctypes.c_uint32(int(delta_x) * WHEEL_DELTA).value,
                        dwFlags=MOUSEEVENTF_HWHEEL,
                    ),
                )
            )
        _send_inputs(events)

    def type_text(self, text: str, press_enter: bool = False) -> None:
        """Type arbitrary Unicode text cleanly using Win32 KEYEVENTF_UNICODE."""
        delay_s = self.config.typing_delay_ms / 1000.0
        for ch in text:
            if self._aborted():
                return
            if ch == "\n":
                self.hotkey(["enter"])
                continue
            if ch == "\t":
                self.hotkey(["tab"])
                continue
            code = ord(ch)
            # Encode surrogate pairs cleanly for full Unicode support
            units = ch.encode("utf-16-le")
            for idx in range(0, len(units), 2):
                u16 = int.from_bytes(units[idx : idx + 2], "little")
                _send_inputs(
                    [
                        INPUT(
                            type=INPUT_KEYBOARD,
                            ki=KEYBDINPUT(wVk=0, wScan=u16, dwFlags=KEYEVENTF_UNICODE),
                        ),
                        INPUT(
                            type=INPUT_KEYBOARD,
                            ki=KEYBDINPUT(
                                wVk=0,
                                wScan=u16,
                                dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
                            ),
                        ),
                    ]
                )
            if delay_s > 0 and code:
                time.sleep(delay_s)

        if press_enter and not self._aborted():
            time.sleep(0.02)
            self.hotkey(["enter"])

    def hotkey(self, keys: list[str]) -> None:
        """Press a key chord (e.g. ['ctrl', 'c'] or ['win', 'r']) cleanly."""
        if not keys or self._aborted():
            return
        vks = [resolve_vk(k) for k in keys]
        downs = [
            INPUT(
                type=INPUT_KEYBOARD,
                ki=KEYBDINPUT(
                    wVk=vk,
                    dwFlags=KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0,
                ),
            )
            for vk in vks
        ]
        ups = [
            INPUT(
                type=INPUT_KEYBOARD,
                ki=KEYBDINPUT(
                    wVk=vk,
                    dwFlags=KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0),
                ),
            )
            for vk in reversed(vks)
        ]
        _send_inputs(downs)
        time.sleep(0.025)
        _send_inputs(ups)
