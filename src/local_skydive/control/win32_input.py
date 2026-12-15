"""Native Win32 SendInput controller (mouse, smooth motion, clicks, scroll, Unicode typing, hotkeys).

All synthetic input goes through Win32 `SendInput`, which sets `LLMHF_INJECTED` / `LLKHF_INJECTED`
so our low-level human-override monitor cleanly distinguishes AI actions from physical user input.
"""

from __future__ import annotations

import ctypes
import math
import os
import threading
import time
from collections.abc import Callable
from ctypes import wintypes

from local_skydive.config import ControlConfig
from local_skydive.vision.coordinates import CoordinateMapper

user32 = ctypes.windll.user32
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

# Clipboard & keyboard helper constants
CF_TEXT = 1
CF_BITMAP = 2
CF_METAFILEPICT = 3
CF_OEMTEXT = 7
CF_DIB = 8
CF_PALETTE = 9
CF_UNICODETEXT = 13
CF_ENHMETAFILE = 14
CF_HDROP = 15
CF_LOCALE = 16
CF_DIBV5 = 17
CF_OWNERDISPLAY = 0x0080
CF_DSPBITMAP = 0x0082
CF_DSPMETAFILEPICT = 0x0083
CF_DSPENHMETAFILE = 0x008E

GMEM_MOVEABLE = 0x0002
MAPVK_VK_TO_VSC = 0
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

# Formats representing images, files, or GDI handles that we must never disturb via clipboard paste
_NON_TEXT_CLIPBOARD_FORMATS: frozenset[int] = frozenset(
    {
        CF_BITMAP,
        CF_METAFILEPICT,
        CF_DIB,
        CF_PALETTE,
        CF_ENHMETAFILE,
        CF_HDROP,
        CF_DIBV5,
        CF_OWNERDISPLAY,
        CF_DSPBITMAP,
        CF_DSPMETAFILEPICT,
        CF_DSPENHMETAFILE,
    }
)

# Registered binary/file/embedded-object clipboard format names that must never be clobbered
_NON_TEXT_REGISTERED_FORMAT_NAMES: frozenset[str] = frozenset(
    {
        "png",
        "jfif",
        "gif",
        "image/png",
        "image/jpeg",
        "embed source",
        "embedded object",
        "filegroupdescriptor",
        "filegroupdescriptorw",
        "filecontents",
        "shell idlist array",
        "preferred dropeffect",
    }
)

# Process-local OLE COM pointer / marshaling formats that must NEVER be copied & restored raw
_UNSAFE_OLE_FORMAT_NAMES: frozenset[str] = frozenset(
    {
        "dataobject",
        "ole private data",
        "object descriptor",
        "link source",
        "link source descriptor",
        "objectlink",
        "ownerlink",
        "native",
        "enterprisedataprotectionid",
    }
)

# Terminal/console hosts where Ctrl+V may be unbound or trigger multi-line paste modals
_NO_PASTE_PROCESSES: frozenset[str] = frozenset(
    {
        "cmd.exe",
        "conhost.exe",
        "powershell.exe",
        "pwsh.exe",
        "windowsterminal.exe",
        "wt.exe",
        "mintty.exe",
        "wezterm-gui.exe",
        "alacritty.exe",
        "hyper.exe",
    }
)

_MAX_SAVED_CLIPBOARD_BYTES = 2 * 1024 * 1024  # 2 MiB safety cap for clipboard snapshot
_CLIPBOARD_RESTORE_DELAY_S = 0.50
_CLIPBOARD_PASTE_MIN_LEN = 4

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
user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
user32.MapVirtualKeyW.restype = wintypes.UINT
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL
user32.CloseClipboard.argtypes = []
user32.CloseClipboard.restype = wintypes.BOOL
user32.EmptyClipboard.argtypes = []
user32.EmptyClipboard.restype = wintypes.BOOL
user32.EnumClipboardFormats.argtypes = [wintypes.UINT]
user32.EnumClipboardFormats.restype = wintypes.UINT
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardData.restype = wintypes.HANDLE
user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
user32.SetClipboardData.restype = wintypes.HANDLE
user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
user32.RegisterClipboardFormatW.restype = wintypes.UINT
user32.GetClipboardFormatNameW.argtypes = [wintypes.UINT, wintypes.LPWSTR, ctypes.c_int]
user32.GetClipboardFormatNameW.restype = ctypes.c_int
user32.GetClipboardSequenceNumber.argtypes = []
user32.GetClipboardSequenceNumber.restype = wintypes.DWORD

kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalLock.restype = wintypes.LPVOID
kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalUnlock.restype = wintypes.BOOL
kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalFree.restype = wintypes.HGLOBAL
kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalSize.restype = ctypes.c_size_t
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

_CF_EXCLUDE_HISTORY = int(user32.RegisterClipboardFormatW("ExcludeClipboardContentFromMonitorProcessing") or 0)
_CF_CAN_INCLUDE_HISTORY = int(user32.RegisterClipboardFormatW("CanIncludeInClipboardHistory") or 0)
_CF_CAN_UPLOAD_CLOUD = int(user32.RegisterClipboardFormatW("CanUploadToCloudClipboard") or 0)
_HISTORY_EXCLUSION_FORMATS: tuple[int, ...] = tuple(
    fmt for fmt in (_CF_EXCLUDE_HISTORY, _CF_CAN_INCLUDE_HISTORY, _CF_CAN_UPLOAD_CLOUD) if fmt
)


def _foreground_process_name() -> str:
    """Fast lookup of the current foreground window's lowercase executable name."""
    try:
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ""
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return ""
        proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not proc:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(512)
            size = wintypes.DWORD(len(buf))
            if kernel32.QueryFullProcessImageNameW(proc, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value).lower()
        finally:
            kernel32.CloseHandle(proc)
    except Exception:
        return ""
    return ""


def _set_clipboard_bytes(fmt: int, data: bytes) -> bool:
    hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, max(1, len(data)))
    if not hmem:
        return False
    ptr = kernel32.GlobalLock(hmem)
    if not ptr:
        kernel32.GlobalFree(hmem)
        return False
    try:
        if data:
            ctypes.memmove(ptr, data, len(data))
    finally:
        kernel32.GlobalUnlock(hmem)
    if not user32.SetClipboardData(fmt, hmem):
        kernel32.GlobalFree(hmem)
        return False
    return True


def _open_clipboard_with_retry(attempts: int = 10, delay_s: float = 0.008) -> bool:
    for _ in range(max(1, attempts)):
        if user32.OpenClipboard(None):
            return True
        time.sleep(delay_s)
    return False


def _clipboard_format_name(fmt: int) -> str:
    """Return lowercase registered Win32 clipboard format name, or '' for standard formats."""
    if fmt < 0xC000:
        return ""
    buf = ctypes.create_unicode_buffer(128)
    nlen = int(user32.GetClipboardFormatNameW(fmt, buf, len(buf)) or 0)
    return buf.value.strip().lower() if nlen > 0 else ""


def _snapshot_text_safe_clipboard() -> list[tuple[int, bytes]] | None:
    """Capture safe text-oriented HGLOBAL clipboard formats if clipboard is empty or text-only.

    Returns None if the clipboard holds non-text binary/image/file/embedded-object data or exceeds
    `_MAX_SAVED_CLIPBOARD_BYTES` so clipboard paste gracefully falls back to keystrokes.
    Skips process-local OLE COM pointer formats (`DataObject`, `Ole Private Data`, etc.) and
    harmless 0-byte marker tags so restored clipboards never contain stale COM pointers.
    """
    formats: list[tuple[int, str]] = []
    fmt = 0
    while True:
        fmt = int(user32.EnumClipboardFormats(fmt))
        if not fmt:
            break
        if fmt in _NON_TEXT_CLIPBOARD_FORMATS:
            return None
        fname = _clipboard_format_name(fmt)
        if fname in _NON_TEXT_REGISTERED_FORMAT_NAMES:
            return None
        formats.append((fmt, fname))

    has_unicode = any(f == CF_UNICODETEXT for f, _ in formats)
    snapshot: list[tuple[int, bytes]] = []
    total_bytes = 0
    for f, fname in formats:
        if f in _HISTORY_EXCLUSION_FORMATS or fname in _UNSAFE_OLE_FORMAT_NAMES:
            continue
        # Windows auto-synthesizes CF_TEXT / CF_OEMTEXT cleanly from CF_UNICODETEXT + CF_LOCALE
        if has_unicode and f in {CF_TEXT, CF_OEMTEXT}:
            continue
        handle = user32.GetClipboardData(f)
        if not handle:
            continue
        size = int(kernel32.GlobalSize(handle))
        if size <= 0:
            # Skip harmless 0-byte marker formats (e.g. VS Code / editor line-copy tags)
            continue
        if total_bytes + size > _MAX_SAVED_CLIPBOARD_BYTES:
            return None
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            continue
        try:
            raw = ctypes.string_at(ptr, size)
        finally:
            kernel32.GlobalUnlock(handle)
        snapshot.append((f, raw))
        total_bytes += size
    return snapshot


def _write_history_exclusion_flags() -> None:
    zero_dword = b"\x00\x00\x00\x00"
    for fmt in _HISTORY_EXCLUSION_FORMATS:
        _set_clipboard_bytes(fmt, zero_dword)


class _ClipboardPasteManager:
    """Thread-safe clipboard paste helper that preserves user clipboard and excludes Win+V history."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._saved_snapshot: list[tuple[int, bytes]] | None = None
        self._has_saved: bool = False
        self._expected_seq: int = 0
        self._restore_timer: threading.Timer | None = None

    def stage_text(self, text: str) -> int | None:
        """Put `text` on clipboard (excluding Win+V history), preserving prior user text clipboard.

        Returns the clipboard sequence number on success, or None if clipboard is busy or holds
        non-text user data (images/files) that must not be touched.
        """
        with self._lock:
            if not _open_clipboard_with_retry():
                return None
            try:
                cur_seq = int(user32.GetClipboardSequenceNumber())
                # If a prior paste restore is still pending AND nobody else changed the clipboard,
                # preserve the ORIGINAL user snapshot instead of overwriting it with our previous paste!
                reusing_saved = self._has_saved and cur_seq == self._expected_seq
                if not reusing_saved:
                    snap = _snapshot_text_safe_clipboard()
                    if snap is None:
                        return None
                    self._saved_snapshot = snap
                    self._has_saved = True

                if self._restore_timer is not None:
                    self._restore_timer.cancel()
                    self._restore_timer = None

                if not user32.EmptyClipboard():
                    return None
                _write_history_exclusion_flags()
                crlf_text = text.replace("\n", "\r\n")
                raw = (crlf_text + "\x00").encode("utf-16-le")
                if not _set_clipboard_bytes(CF_UNICODETEXT, raw):
                    # Best-effort restore of previous clipboard contents before failing
                    if self._saved_snapshot:
                        for fmt, prev_raw in self._saved_snapshot:
                            _set_clipboard_bytes(fmt, prev_raw)
                    self._saved_snapshot = None
                    self._has_saved = False
                    return None
            finally:
                user32.CloseClipboard()

            seq = int(user32.GetClipboardSequenceNumber())
            self._expected_seq = seq
            return seq

    def schedule_restore(self, seq: int, delay_s: float = _CLIPBOARD_RESTORE_DELAY_S) -> None:
        """Restore the original user clipboard after `delay_s` only if nobody else modified it."""
        with self._lock:
            if self._restore_timer is not None:
                self._restore_timer.cancel()
            timer = threading.Timer(delay_s, self._restore_if_unchanged, args=(seq,))
            timer.daemon = True
            self._restore_timer = timer
            timer.start()

    def _restore_if_unchanged(self, seq: int) -> None:
        with self._lock:
            if not self._has_saved or self._expected_seq != seq:
                return
            if int(user32.GetClipboardSequenceNumber()) != seq:
                self._saved_snapshot = None
                self._has_saved = False
                self._restore_timer = None
                return
            if not _open_clipboard_with_retry(attempts=6, delay_s=0.01):
                return
            try:
                if int(user32.GetClipboardSequenceNumber()) != seq:
                    return
                user32.EmptyClipboard()
                if self._saved_snapshot:
                    _write_history_exclusion_flags()
                    for fmt, raw in self._saved_snapshot:
                        _set_clipboard_bytes(fmt, raw)
            finally:
                user32.CloseClipboard()
                self._saved_snapshot = None
                self._has_saved = False
                self._restore_timer = None


_clipboard_paste_mgr = _ClipboardPasteManager()


def _vk_to_scancode(vk: int) -> int:
    try:
        return int(user32.MapVirtualKeyW(int(vk), MAPVK_VK_TO_VSC)) & 0xFF
    except Exception:
        return 0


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


def _focused_input_state() -> tuple[int, bool, str | None]:
    """Query `(control_type, is_password, value_or_none)` for the focused UIA input (~1-3ms)."""
    try:
        from local_skydive.control.window_info import get_focused_uia_input_state

        return get_focused_uia_input_state(timeout_ms=35)
    except Exception:
        return 0, False, None


class Win32Controller:
    """High-speed, smooth, interruptible Windows mouse & keyboard executor."""

    def __init__(
        self,
        config: ControlConfig | None = None,
        abort_check: Callable[[], bool] | None = None,
        on_cursor_step: Callable[[int, int], None] | None = None,
        cursor_pos_getter: Callable[[], tuple[int, int]] | None = None,
        focused_input_state_getter: Callable[[], tuple[int, bool, str | None]] | None = None,
    ) -> None:
        self.config = config or ControlConfig()
        self._abort_check = abort_check
        self._on_cursor_step = on_cursor_step
        self._get_cursor_pos = cursor_pos_getter or get_cursor_position
        self._get_focused_input_state = focused_input_state_getter or _focused_input_state
        self.last_error: str = ""

    def _aborted(self) -> bool:
        return bool(self._abort_check and self._abort_check())

    def move_to(self, px: int, py: int, mapper: CoordinateMapper, smooth: bool = True) -> bool:
        """Move the OS pointer to physical pixel `(px, py)` and verify real cursor progress.

        Only emits `on_cursor_step` with verified OS cursor positions so overlay ghost trails
        never diverge from the real cursor when Windows blocks input (e.g. UIPI on elevated windows).
        Returns True if cursor reached/progressed toward target, False if aborted or blocked.
        """
        self.last_error = ""
        if self._aborted():
            return False

        start_x, start_y = self._get_cursor_pos()
        dist = math.hypot(px - start_x, py - start_y)
        if dist < 4:
            if self._jump_mouse(px, py, mapper) == 0:
                self.last_error = f"SendInput rejected mouse move at ({px},{py})"
                return False
            return True

        use_smooth = smooth and (
            self.config.speed_mode != "fastest" and self.config.pointer_speed < 3.5
        )
        if not use_smooth:
            if self._jump_mouse(px, py, mapper) == 0:
                self.last_error = f"SendInput rejected mouse move to ({px},{py})"
                return False
            ax, ay = self._get_cursor_pos()
            moved = math.hypot(ax - start_x, ay - start_y)
            rem = math.hypot(px - ax, py - ay)
            if (dist >= 8.0 and moved < 1.0 and rem > 6.0) or (
                dist >= 16.0 and rem > 24.0 and moved < max(4.0, dist * 0.15)
            ):
                # Give DWM/kernel a brief beat before concluding cursor is frozen (UIPI / lock)
                time.sleep(0.005)
                if self._aborted():
                    return False
                ax, ay = self._get_cursor_pos()
                moved = math.hypot(ax - start_x, ay - start_y)
                rem = math.hypot(px - ax, py - ay)
            if moved >= 1.0 and self._on_cursor_step:
                self._on_cursor_step(ax, ay)
            if (dist >= 8.0 and moved < 1.0 and rem > 6.0) or (
                dist >= 16.0 and rem > 24.0 and moved < max(4.0, dist * 0.15)
            ):
                self.last_error = (
                    f"OS cursor did not move (actual=({ax},{ay}), target=({px},{py}), "
                    f"start=({start_x},{start_y}))"
                )
                return False
            return True

        # Crisp wall-clock-paced Skydive glide: immune to Windows 15.6ms sleep quantization stretching!
        base_duration = min(0.14, max(0.022, dist / 9000.0))
        duration = base_duration / max(0.3, self.config.pointer_speed)
        t_start = time.monotonic()

        last_actual = (start_x, start_y)
        max_moved = 0.0
        stalled_steps = 0
        max_iters = 20

        for step_idx in range(1, max_iters + 1):
            if self._aborted():
                return False
            elapsed = time.monotonic() - t_start
            t = 1.0 if step_idx == max_iters else min(1.0, max(step_idx / max_iters, elapsed / max(0.005, duration)))
            # Cubic ease-out for crisp Skydive pointer glide
            eased = 1.0 - (1.0 - t) ** 3
            cx = round(start_x + (px - start_x) * eased)
            cy = round(start_y + (py - start_y) * eased)
            if self._jump_mouse(cx, cy, mapper) == 0:
                self.last_error = f"SendInput rejected mouse move to ({px},{py})"
                return False
            if t < 1.0:
                remaining_s = max(0.0, duration - (time.monotonic() - t_start))
                time.sleep(min(0.008, remaining_s))
            else:
                time.sleep(0.005)
            if self._aborted():
                return False
            ax, ay = self._get_cursor_pos()
            step_moved = math.hypot(ax - last_actual[0], ay - last_actual[1])
            from_start = math.hypot(ax - start_x, ay - start_y)
            if step_moved >= 1.0:
                last_actual = (ax, ay)
                max_moved = max(max_moved, from_start)
                stalled_steps = 0
                if self._on_cursor_step:
                    self._on_cursor_step(ax, ay)
            elif math.hypot(cx - last_actual[0], cy - last_actual[1]) >= 10.0:
                stalled_steps += 1
                if stalled_steps >= 3 and max_moved < 4.0:
                    self.last_error = (
                        f"OS cursor stayed frozen at ({ax},{ay}) while moving to ({px},{py}) "
                        "— input may be blocked by an elevated window (UIPI) or cursor lock"
                    )
                    return False
            if t >= 1.0:
                break

        fx, fy = self._get_cursor_pos()
        if math.hypot(fx - last_actual[0], fy - last_actual[1]) >= 1.0 and self._on_cursor_step:
            self._on_cursor_step(fx, fy)
        from_start = math.hypot(fx - start_x, fy - start_y)
        rem = math.hypot(px - fx, py - fy)
        if (dist >= 8.0 and from_start < 1.0 and rem > 6.0) or (
            dist >= 16.0 and rem > 24.0 and from_start < max(4.0, dist * 0.15)
        ):
            self.last_error = (
                f"OS cursor did not reach target (actual=({fx},{fy}), target=({px},{py}), "
                f"start=({start_x},{start_y}))"
            )
            return False
        return True

    def _jump_mouse(self, px: int, py: int, mapper: CoordinateMapper) -> int:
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
        return _send_inputs([inp])

    def click(
        self,
        px: int,
        py: int,
        mapper: CoordinateMapper,
        button: str = "left",
        clicks: int = 1,
    ) -> bool:
        self.last_error = ""
        if not self.move_to(px, py, mapper, smooth=True):
            return False
        if self._aborted():
            return False

        down_flag, up_flag = {
            "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
            "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
            "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
        }.get(button, (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP))

        for i in range(max(1, clicks)):
            if self._aborted():
                return False
            sent = _send_inputs(
                [
                    INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=down_flag)),
                    INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=up_flag)),
                ]
            )
            if sent == 0:
                self.last_error = f"SendInput rejected mouse {button} click at ({px},{py})"
                return False
            if i + 1 < clicks:
                time.sleep(0.035)
        return True

    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        mapper: CoordinateMapper,
        button: str = "left",
    ) -> bool:
        self.last_error = ""
        if not self.move_to(x1, y1, mapper, smooth=True):
            return False
        if self._aborted():
            return False
        down_flag, up_flag = (
            (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP)
            if button == "right"
            else (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP)
        )
        if _send_inputs([INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=down_flag))]) == 0:
            self.last_error = f"SendInput rejected mouse {button} down at ({x1},{y1})"
            return False
        moved = False
        try:
            time.sleep(0.025)
            moved = self.move_to(x2, y2, mapper, smooth=True)
            if moved and not self._aborted():
                time.sleep(0.025)
        finally:
            _send_inputs([INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=up_flag))])
        return bool(moved and not self._aborted())

    def scroll(
        self,
        px: int | None,
        py: int | None,
        mapper: CoordinateMapper,
        delta_y: int = 0,
        delta_x: int = 0,
    ) -> bool:
        self.last_error = ""
        if px is not None and py is not None and not self.move_to(px, py, mapper, smooth=True):
            return False
        if self._aborted():
            return False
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
        if events and _send_inputs(events) == 0:
            self.last_error = "SendInput rejected scroll event"
            return False
        return True

    def _type_segment_unicode(self, segment: str) -> bool:
        """Type a text segment character-by-character using paced Win32 KEYEVENTF_UNICODE.

        Separates key-down and key-up and paces characters so Windows 11 WinUI3 / RichEditD2DPT
        controls finish draining `VK_PACKET` without overwriting or repeating characters.
        """
        delay_s = self.config.typing_delay_ms / 1000.0
        for ch in segment:
            if self._aborted():
                return False
            if ch == "\n":
                if not self.hotkey(["enter"]):
                    return False
                if delay_s > 0:
                    time.sleep(min(0.02, delay_s))
                continue
            code = ord(ch)
            units = ch.encode("utf-16-le")
            u16_list = [int.from_bytes(units[idx : idx + 2], "little") for idx in range(0, len(units), 2)]
            if delay_s >= 0.008:
                # Send all UTF-16 code units (including surrogate pairs) DOWN together, brief pause, then UP together
                downs = [
                    INPUT(
                        type=INPUT_KEYBOARD,
                        ki=KEYBDINPUT(wVk=0, wScan=u16, dwFlags=KEYEVENTF_UNICODE),
                    )
                    for u16 in u16_list
                ]
                if _send_inputs(downs) == 0:
                    self.last_error = "SendInput rejected keyboard Unicode input"
                    return False
                time.sleep(0.002)
                ups = [
                    INPUT(
                        type=INPUT_KEYBOARD,
                        ki=KEYBDINPUT(
                            wVk=0,
                            wScan=u16,
                            dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
                        ),
                    )
                    for u16 in u16_list
                ]
                if _send_inputs(ups) == 0:
                    self.last_error = "SendInput rejected keyboard Unicode keyup"
                    return False
            else:
                batch = [
                    INPUT(
                        type=INPUT_KEYBOARD,
                        ki=KEYBDINPUT(wVk=0, wScan=u16, dwFlags=KEYEVENTF_UNICODE),
                    )
                    for u16 in u16_list
                ] + [
                    INPUT(
                        type=INPUT_KEYBOARD,
                        ki=KEYBDINPUT(
                            wVk=0,
                            wScan=u16,
                            dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
                        ),
                    )
                    for u16 in u16_list
                ]
                if _send_inputs(batch) == 0:
                    self.last_error = "SendInput rejected keyboard Unicode input"
                    return False
            if delay_s > 0 and code:
                time.sleep(delay_s)
        return not self._aborted()

    def _try_paste_segment(self, segment: str) -> bool:
        """Atomically paste `segment` via Ctrl+V while preserving user clipboard & Win+V history.

        Bypasses clipboard on password fields (security + avoids paste-blocked login forms) and
        verifies UIA ValuePattern change when supported so `onpaste="return false"` inputs
        automatically fall back to paced Unicode typing.
        """
        if not self.config.use_clipboard_paste or len(segment) < _CLIPBOARD_PASTE_MIN_LEN:
            return False
        if _foreground_process_name() in _NO_PASTE_PROCESSES:
            return False
        try:
            _ctype, is_password, before_val = self._get_focused_input_state()
        except Exception:
            is_password, before_val = False, None
        if is_password:
            return False
        seq = _clipboard_paste_mgr.stage_text(segment)
        if seq is None:
            return False
        try:
            ok = self.hotkey(["ctrl", "v"])
            if ok and not self._aborted():
                time.sleep(0.055)
            if not ok or self._aborted():
                return False
            # If focused input exposes UIA ValuePattern, verify paste actually mutated it
            if before_val is not None:
                seg_probe = segment.replace("\r\n", "\n").strip()
                try:
                    _, _, after_val = self._get_focused_input_state()
                except Exception:
                    after_val = None
                if (
                    after_val is not None
                    and after_val == before_val
                    and seg_probe
                    and seg_probe not in after_val
                ):
                    # Give slow Electron/browser tabs one extra beat before declaring paste blocked
                    time.sleep(0.04)
                    if self._aborted():
                        return False
                    try:
                        _, _, after_val2 = self._get_focused_input_state()
                    except Exception:
                        after_val2 = None
                    if (
                        after_val2 is not None
                        and after_val2 == before_val
                        and seg_probe not in after_val2
                    ):
                        return False
            return True
        finally:
            _clipboard_paste_mgr.schedule_restore(seq)

    def type_text(self, text: str, press_enter: bool = False) -> bool:
        """Reliably type arbitrary Unicode text at Skydive speed without held/dropped characters.

        Uses atomic clipboard paste (preserving user clipboard and excluding Win+V history) for
        multi-character text segments so Windows 11 RichEdit/WinUI3/Electron/browser inputs receive
        100% exact text in ~70ms regardless of length, with paced KEYEVENTF_UNICODE fallback for
        short 1-3 char strings, legacy consoles, or when the user's clipboard holds images/files.
        """
        self.last_error = ""
        if self._aborted():
            return False
        normalized_text = text.replace("\r\n", "\n").replace("\r", "\n")
        if normalized_text:
            # Split on Tab so tabbing across form fields still invokes real Tab keystrokes
            segments = normalized_text.split("\t")
            used_paste = False
            for seg_idx, segment in enumerate(segments):
                if self._aborted():
                    return False
                if segment:
                    if self._try_paste_segment(segment):
                        used_paste = True
                    else:
                        if self._aborted() or self.last_error:
                            return False
                        if not self._type_segment_unicode(segment):
                            return False
                if seg_idx + 1 < len(segments):
                    if not self.hotkey(["tab"]):
                        return False
                    time.sleep(0.02)
        else:
            used_paste = False

        if press_enter and not self._aborted():
            if used_paste or self.config.typing_delay_ms > 0:
                time.sleep(0.03 if used_paste else 0.02)
            return self.hotkey(["enter"])
        return not self._aborted()

    def hotkey(self, keys: list[str]) -> bool:
        """Press a key chord (e.g. ['ctrl', 'c'] or ['win', 'r']) cleanly with hardware scan codes.

        Returns True if the chord executed, False if aborted, blocked, or any key is unsupported.
        Always releases every key pressed down even on error or mid-chord abort.
        """
        self.last_error = ""
        if not keys or self._aborted():
            return False
        try:
            vks = [resolve_vk(k) for k in keys]
        except ValueError:
            return False

        pressed: list[tuple[int, int]] = []
        try:
            for vk in vks:
                if self._aborted():
                    return False
                scan = _vk_to_scancode(vk)
                flags = KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0
                sent = _send_inputs(
                    [INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags))]
                )
                if sent == 0:
                    self.last_error = f"SendInput rejected hotkey {'+'.join(keys)}"
                    return False
                pressed.append((vk, scan))
            if not self._aborted():
                time.sleep(0.008 if self.config.speed_mode == "fastest" else 0.015)
            return not self._aborted()
        finally:
            if pressed:
                ups = [
                    INPUT(
                        type=INPUT_KEYBOARD,
                        ki=KEYBDINPUT(
                            wVk=vk,
                            wScan=scan,
                            dwFlags=KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0),
                        ),
                    )
                    for vk, scan in reversed(pressed)
                ]
                _send_inputs(ups)
