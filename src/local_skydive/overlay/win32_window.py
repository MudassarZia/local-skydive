"""Win32 window helpers: exclude overlays from screen capture, click-through, and DPI mapping."""

from __future__ import annotations

import ctypes
from collections.abc import Sequence
from ctypes import wintypes
from dataclasses import dataclass

from local_skydive.models import ScreenRegion

user32 = ctypes.windll.user32

LONG_PTR = ctypes.c_ssize_t


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
user32.GetMonitorInfoW.restype = wintypes.BOOL
user32.SetWindowPos.argtypes = [
    wintypes.HWND,
    wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
user32.SetWindowPos.restype = wintypes.BOOL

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

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020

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


def set_window_click_through(hwnd: int, click_through: bool) -> bool:
    """Dynamically toggle Win32 WS_EX_TRANSPARENT pass-through on an interactive layered window.

    Preserves all other extended styles (including WS_EX_LAYERED and WDA_EXCLUDEFROMCAPTURE)
    and flushes hit-test caching via SetWindowPos(SWP_FRAMECHANGED).
    """
    if not hwnd:
        return False
    try:
        h = wintypes.HWND(hwnd)
        style = int(_get_window_long_ptr(h, GWL_EXSTYLE))
        if click_through:
            new_style = style | WS_EX_LAYERED | WS_EX_TRANSPARENT
        else:
            new_style = style & ~WS_EX_TRANSPARENT
        if new_style != style:
            _set_window_long_ptr(h, GWL_EXSTYLE, new_style)
            user32.SetWindowPos(
                h,
                0,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
            )
        after = int(_get_window_long_ptr(h, GWL_EXSTYLE))
        return bool(after & WS_EX_TRANSPARENT) == bool(click_through)
    except Exception:
        return False


@dataclass(frozen=True)
class ScreenMapping:
    """Exact physical-Win32 to Qt-logical geometry pair for one monitor."""

    physical: ScreenRegion
    logical: ScreenRegion
    dpr: float = 1.0


def _union_regions(regions: Sequence[ScreenRegion]) -> ScreenRegion | None:
    if not regions:
        return None
    left = min(r.left for r in regions)
    top = min(r.top for r in regions)
    right = max(r.right for r in regions)
    bottom = max(r.bottom for r in regions)
    return ScreenRegion(
        left=int(left),
        top=int(top),
        width=max(1, int(right - left)),
        height=max(1, int(bottom - top)),
    )


def get_qt_screen_mappings() -> list[ScreenMapping]:
    """Build per-monitor physical-to-logical mappings from Qt QScreens + Win32 GetMonitorInfoW."""
    mappings: list[ScreenMapping] = []
    try:
        from PySide6.QtGui import QGuiApplication

        screens = QGuiApplication.screens()
        for screen in screens:
            geom = screen.geometry()
            logical = ScreenRegion(
                left=int(geom.left()),
                top=int(geom.top()),
                width=max(1, int(geom.width())),
                height=max(1, int(geom.height())),
            )
            dpr = float(screen.devicePixelRatio() or 1.0)
            physical: ScreenRegion | None = None
            try:
                ni = screen.nativeInterface()
                hmon = ni.handle() if ni is not None and hasattr(ni, "handle") else None
                if hmon:
                    mi = MONITORINFO()
                    mi.cbSize = ctypes.sizeof(MONITORINFO)
                    if user32.GetMonitorInfoW(wintypes.HMONITOR(int(hmon)), ctypes.byref(mi)):
                        rc = mi.rcMonitor
                        physical = ScreenRegion(
                            left=int(rc.left),
                            top=int(rc.top),
                            width=max(1, int(rc.right - rc.left)),
                            height=max(1, int(rc.bottom - rc.top)),
                        )
            except Exception:
                physical = None

            if physical is None:
                physical = ScreenRegion(
                    left=logical.left,
                    top=logical.top,
                    width=max(1, int(round(logical.width * dpr))),
                    height=max(1, int(round(logical.height * dpr))),
                )
            mappings.append(ScreenMapping(physical=physical, logical=logical, dpr=dpr))
    except Exception:
        return []
    return mappings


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


def _pick_screen_mapping(
    px: float, py: float, screens: Sequence[ScreenMapping]
) -> ScreenMapping:
    # 1. Exact interior hit
    for m in screens:
        if m.physical.left <= px < m.physical.right and m.physical.top <= py < m.physical.bottom:
            return m
    # 2. Inclusive edge hit (e.g. bottom/right border pixel)
    for m in screens:
        if m.physical.left <= px <= m.physical.right and m.physical.top <= py <= m.physical.bottom:
            return m
    # 3. Nearest monitor by squared distance to its physical rectangle
    def _dist_sq(m: ScreenMapping) -> float:
        dx = max(m.physical.left - px, 0.0, px - m.physical.right)
        dy = max(m.physical.top - py, 0.0, py - m.physical.bottom)
        return dx * dx + dy * dy

    return min(screens, key=_dist_sq)


def physical_to_logical_with_screen(
    px: float,
    py: float,
    physical_desktop: ScreenRegion,
    logical_desktop: ScreenRegion,
    *,
    screens: Sequence[ScreenMapping] | None = None,
) -> tuple[float, float, ScreenRegion]:
    """Map physical Win32 desktop pixels to Qt logical coordinates AND return that screen's logical bounds."""
    active_screens: Sequence[ScreenMapping] | None = screens
    if active_screens is None:
        live = get_qt_screen_mappings()
        if (
            live
            and _union_regions([m.physical for m in live]) == physical_desktop
            and _union_regions([m.logical for m in live]) == logical_desktop
        ):
            active_screens = live

    if active_screens:
        chosen = _pick_screen_mapping(px, py, active_screens)
        sx = chosen.logical.width / max(1, chosen.physical.width)
        sy = chosen.logical.height / max(1, chosen.physical.height)
        lx = chosen.logical.left + (px - chosen.physical.left) * sx
        ly = chosen.logical.top + (py - chosen.physical.top) * sy
        return float(lx), float(ly), chosen.logical

    sx = logical_desktop.width / max(1, physical_desktop.width)
    sy = logical_desktop.height / max(1, physical_desktop.height)
    lx = logical_desktop.left + (px - physical_desktop.left) * sx
    ly = logical_desktop.top + (py - physical_desktop.top) * sy
    return float(lx), float(ly), logical_desktop


def physical_to_logical_point(
    px: float,
    py: float,
    physical_desktop: ScreenRegion,
    logical_desktop: ScreenRegion,
    *,
    screens: Sequence[ScreenMapping] | None = None,
) -> tuple[float, float]:
    """Map physical Win32 desktop pixels into Qt logical coordinates with per-screen mixed-DPI support."""
    lx, ly, _ = physical_to_logical_with_screen(
        px,
        py,
        physical_desktop,
        logical_desktop,
        screens=screens,
    )
    return lx, ly
