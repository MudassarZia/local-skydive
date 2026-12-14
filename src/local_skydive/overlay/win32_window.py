"""Win32 window helpers: exclude overlays from screen capture, click-through, and DPI mapping."""

from __future__ import annotations

import ctypes
from ctypes import wintypes

from local_skydive.models import ScreenRegion

user32 = ctypes.windll.user32

LONG_PTR = ctypes.c_ssize_t

user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.SetWindowDisplayAffinity.restype = wintypes.BOOL

_get_window_long_ptr = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
_set_window_long_ptr = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
_get_window_long_ptr.argtypes = [wintypes.HWND, ctypes.c_int]
_get_window_long_ptr.restype = LONG_PTR
_set_window_long_ptr.argtypes = [wintypes.HWND, ctypes.c_int, LONG_PTR]
_set_window_long_ptr.restype = LONG_PTR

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
        return bool(user32.SetWindowDisplayAffinity(wintypes.HWND(hwnd), WDA_EXCLUDEFROMCAPTURE))
    except Exception:
        return False


def make_window_click_through(hwnd: int) -> bool:
    """Apply Win32 extended styles so all mouse clicks pass straight through the window."""
    if not hwnd:
        return False
    try:
        style = int(_get_window_long_ptr(wintypes.HWND(hwnd), GWL_EXSTYLE))
        new_style = style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
        _set_window_long_ptr(wintypes.HWND(hwnd), GWL_EXSTYLE, new_style)
        return True
    except Exception:
        return False


def get_qt_logical_desktop(fallback: ScreenRegion) -> ScreenRegion:
    """Return the Qt device-independent (logical) virtual desktop spanning all QScreens."""
    try:
        from PySide6.QtGui import QGuiApplication

        screens = QGuiApplication.screens()
        if not screens:
            return fallback
        left = min(s.geometry().left() for s in screens)
        top = min(s.geometry().top() for s in screens)
        right = max(s.geometry().left() + s.geometry().width() for s in screens)
        bottom = max(s.geometry().top() + s.geometry().height() for s in screens)
        return ScreenRegion(
            left=int(left),
            top=int(top),
            width=max(1, int(right - left)),
            height=max(1, int(bottom - top)),
        )
    except Exception:
        return fallback


def physical_to_logical_point(
    px: float,
    py: float,
    physical_desktop: ScreenRegion,
    logical_desktop: ScreenRegion,
) -> tuple[float, float]:
    """Map physical Win32 desktop pixels into Qt device-independent logical desktop coordinates."""
    sx = logical_desktop.width / max(1, physical_desktop.width)
    sy = logical_desktop.height / max(1, physical_desktop.height)
    lx = logical_desktop.left + (px - physical_desktop.left) * sx
    ly = logical_desktop.top + (py - physical_desktop.top) * sy
    return float(lx), float(ly)
