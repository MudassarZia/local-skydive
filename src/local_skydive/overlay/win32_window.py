"""Win32 window helpers: exclude overlays from screen capture & enforce click-through."""

from __future__ import annotations

import ctypes

user32 = ctypes.windll.user32

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOPMOST = 0x00000008

# Windows 10 2004+ / Windows 11: window is invisible to screen capture (BitBlt / DXGI / mss)
WDA_EXCLUDEFROMCAPTURE = 0x00000011


def exclude_window_from_capture(hwnd: int) -> bool:
    """Make a top-level HWND invisible to mss/DXGI screen capture while visible to the human eye."""
    if not hwnd:
        return False
    try:
        return bool(user32.SetWindowDisplayAffinity(ctypes.wintypes.HWND(hwnd), WDA_EXCLUDEFROMCAPTURE))
    except Exception:
        return False


def make_window_click_through(hwnd: int) -> bool:
    """Apply Win32 extended styles so all mouse clicks pass straight through the window."""
    if not hwnd:
        return False
    try:
        get_fn = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
        set_fn = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
        style = int(get_fn(ctypes.wintypes.HWND(hwnd), GWL_EXSTYLE))
        new_style = style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
        set_fn(ctypes.wintypes.HWND(hwnd), GWL_EXSTYLE, new_style)
        return True
    except Exception:
        return False
