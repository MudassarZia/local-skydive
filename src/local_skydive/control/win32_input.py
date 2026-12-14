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

# Common Windows Virtual-Key codes (including frequent VLM/LLM key aliases)
VK_MAP: dict[str, int] = {
    "backspace": 0x08,
    "back_space": 0x08,
    "bksp": 0x08,
    "bs": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "ret": 0x0D,
    "cr": 0x0D,
    "enter_key": 0x0D,
    "return_key": 0x0D,
    "shift": 0x10,
    "lshift": 0x10,
    "shift_l": 0x10,
    "left_shift": 0x10,
    "rshift": 0x10,
    "shift_r": 0x10,
    "right_shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "lctrl": 0x11,
    "ctrl_l": 0x11,
    "control_l": 0x11,
    "left_ctrl": 0x11,
    "left_control": 0x11,
    "rctrl": 0x11,
    "ctrl_r": 0x11,
    "control_r": 0x11,
    "right_ctrl": 0x11,
    "right_control": 0x11,
    "alt": 0x12,
    "menu": 0x12,
    "option": 0x12,
    "opt": 0x12,
    "lalt": 0x12,
    "alt_l": 0x12,
    "left_alt": 0x12,
    "option_l": 0x12,
    "left_option": 0x12,
    "ralt": 0x12,
    "alt_r": 0x12,
    "right_alt": 0x12,
    "option_r": 0x12,
    "right_option": 0x12,
    "altgr": 0x12,
    "pause": 0x13,
    "capslock": 0x14,
    "caps_lock": 0x14,
    "caps": 0x14,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "spacebar": 0x20,
    "space_bar": 0x20,
    "pageup": 0x21,
    "page_up": 0x21,
    "pgup": 0x21,
    "pg_up": 0x21,
    "prior": 0x21,
    "pagedown": 0x22,
    "page_down": 0x22,
    "pgdn": 0x22,
    "pg_dn": 0x22,
    "pgdown": 0x22,
    "next": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "arrow_left": 0x25,
    "left_arrow": 0x25,
    "arrowleft": 0x25,
    "leftarrow": 0x25,
    "up": 0x26,
    "arrow_up": 0x26,
    "up_arrow": 0x26,
    "arrowup": 0x26,
    "uparrow": 0x26,
    "right": 0x27,
    "arrow_right": 0x27,
    "right_arrow": 0x27,
    "arrowright": 0x27,
    "rightarrow": 0x27,
    "down": 0x28,
    "arrow_down": 0x28,
    "down_arrow": 0x28,
    "arrowdown": 0x28,
    "downarrow": 0x28,
    "printscreen": 0x2C,
    "print_screen": 0x2C,
    "prtsc": 0x2C,
    "prtscn": 0x2C,
    "prtscr": 0x2C,
    "snapshot": 0x2C,
    "insert": 0x2D,
    "ins": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "forward_delete": 0x2E,
    "win": 0x5B,
    "lwin": 0x5B,
    "win_l": 0x5B,
    "left_win": 0x5B,
    "win_key": 0x5B,
    "windows": 0x5B,
    "windows_l": 0x5B,
    "left_windows": 0x5B,
    "windows_key": 0x5B,
    "super": 0x5B,
    "super_l": 0x5B,
    "left_super": 0x5B,
    "super_key": 0x5B,
    "cmd": 0x5B,
    "cmd_l": 0x5B,
    "left_cmd": 0x5B,
    "command": 0x5B,
    "command_l": 0x5B,
    "left_command": 0x5B,
    "meta": 0x5B,
    "meta_l": 0x5B,
    "left_meta": 0x5B,
    "rwin": 0x5C,
    "win_r": 0x5C,
    "right_win": 0x5C,
    "windows_r": 0x5C,
    "right_windows": 0x5C,
    "super_r": 0x5C,
    "right_super": 0x5C,
    "cmd_r": 0x5C,
    "right_cmd": 0x5C,
    "command_r": 0x5C,
    "right_command": 0x5C,
    "meta_r": 0x5C,
    "right_meta": 0x5C,
    "apps": 0x5D,
    "context_menu": 0x5D,
    "contextmenu": 0x5D,
    "numpad_0": 0x60,
    "numpad_1": 0x61,
    "numpad_2": 0x62,
    "numpad_3": 0x63,
    "numpad_4": 0x64,
    "numpad_5": 0x65,
    "numpad_6": 0x66,
    "numpad_7": 0x67,
    "numpad_8": 0x68,
    "numpad_9": 0x69,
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
    "f13": 0x7C,
    "f14": 0x7D,
    "f15": 0x7E,
    "f16": 0x7F,
    "f17": 0x80,
    "f18": 0x81,
    "f19": 0x82,
    "f20": 0x83,
    "f21": 0x84,
    "f22": 0x85,
    "f23": 0x86,
    "f24": 0x87,
    "numlock": 0x90,
    "num_lock": 0x90,
    "scrolllock": 0x91,
    "scroll_lock": 0x91,
    "volume_mute": 0xAD,
    "volume_down": 0xAE,
    "volume_up": 0xAF,
    "media_next": 0xB0,
    "media_prev": 0xB1,
    "media_play_pause": 0xB3,
    "minus": 0xBD,
    "dash": 0xBD,
    "hyphen": 0xBD,
    "equal": 0xBB,
    "equals": 0xBB,
    "plus": 0xBB,
    "comma": 0xBC,
    "period": 0xBE,
    "dot": 0xBE,
    "slash": 0xBF,
    "forward_slash": 0xBF,
    "semicolon": 0xBA,
    "quote": 0xDE,
    "apostrophe": 0xDE,
    "bracketleft": 0xDB,
    "left_bracket": 0xDB,
    "lbracket": 0xDB,
    "bracketright": 0xDD,
    "right_bracket": 0xDD,
    "rbracket": 0xDD,
    "backslash": 0xDC,
    "back_slash": 0xDC,
    "grave": 0xC0,
    "backtick": 0xC0,
    "tilde": 0xC0,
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


# Explicit 64-bit-safe Win32 ctypes signatures to avoid pointer/handle truncation on x64 Windows
user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT
user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.VkKeyScanW.argtypes = [wintypes.WCHAR]
user32.VkKeyScanW.restype = ctypes.c_short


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
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def resolve_vk(key: str) -> int:
    """Resolve a human-readable key name into a Windows Virtual-Key code."""
    if key == " ":
        return 0x20
    raw = key.strip().lower()
    if raw in VK_MAP:
        return VK_MAP[raw]
    normalized = raw.replace("-", "_").replace(" ", "_")
    if normalized in VK_MAP:
        return VK_MAP[normalized]
    compact = normalized.replace("_", "")
    if compact in VK_MAP:
        return VK_MAP[compact]
    if len(raw) == 1:
        ch = raw.upper()
        if "A" <= ch <= "Z" or "0" <= ch <= "9":
            return ord(ch)
        if ord(raw) <= 0xFFFF:
            res = int(user32.VkKeyScanW(raw))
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
        normalized_text = text.replace("\r\n", "\n").replace("\r", "\n")
        for ch in normalized_text:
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

    def hotkey(self, keys: list[str]) -> bool:
        """Press a key chord (e.g. ['ctrl', 'c'] or ['win', 'r']) cleanly.

        Returns True if the chord executed, False if aborted or if any key is unsupported.
        Always releases every key pressed down even on error or mid-chord abort.
        """
        if not keys or self._aborted():
            return False
        try:
            vks = [resolve_vk(k) for k in keys]
        except ValueError:
            return False

        pressed: list[int] = []
        try:
            for vk in vks:
                if self._aborted():
                    return False
                flags = KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0
                _send_inputs([INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk, dwFlags=flags))])
                pressed.append(vk)
            if not self._aborted():
                time.sleep(0.025)
            return not self._aborted()
        finally:
            if pressed:
                ups = [
                    INPUT(
                        type=INPUT_KEYBOARD,
                        ki=KEYBDINPUT(
                            wVk=vk,
                            dwFlags=KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0),
                        ),
                    )
                    for vk in reversed(pressed)
                ]
                _send_inputs(ups)
