"""Windows foreground window inspection, elevation detection, and optional fast UIA grounding."""

from __future__ import annotations

import ctypes
import os
import time
from collections import deque
from collections.abc import Sequence
from ctypes import wintypes
from functools import lru_cache

from local_skydive.models import WindowContext

user32 = ctypes.windll.user32
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
try:
    dwmapi = ctypes.WinDLL("dwmapi")
except Exception:
    dwmapi = None

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION_CLASS = 20
ERROR_ACCESS_DENIED = 5
GA_ROOT = 2
GW_HWNDNEXT = 2
SW_RESTORE = 9
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
DWMWA_CLOAKED = 14

_SHELL_CHROME_CLASSES: frozenset[str] = frozenset(
    {
        "Shell_TrayWnd",
        "Shell_SecondaryTrayWnd",
        "Progman",
        "WorkerW",
        "NotifyIconOverflowWindow",
        "TopLevelWindowForOverflowXamlIsland",
    }
)
_DESKTOP_FALLBACK_ORDER: tuple[str, ...] = ("Progman", "WorkerW", "Shell_TrayWnd")
_DESKTOP_FALLBACK_CLASSES: frozenset[str] = frozenset(_DESKTOP_FALLBACK_ORDER)

_UIA_MODULE = None


class TOKEN_ELEVATION(ctypes.Structure):
    _fields_ = [("TokenIsElevated", wintypes.DWORD)]


# Explicit 64-bit-safe Win32 ctypes signatures to avoid HANDLE/HWND truncation on x64 Windows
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

advapi32.OpenProcessToken.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.HANDLE),
]
advapi32.OpenProcessToken.restype = wintypes.BOOL
advapi32.GetTokenInformation.argtypes = [
    wintypes.HANDLE,
    ctypes.c_int,
    wintypes.LPVOID,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
]
advapi32.GetTokenInformation.restype = wintypes.BOOL

user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.WindowFromPoint.argtypes = [wintypes.POINT]
user32.WindowFromPoint.restype = wintypes.HWND
user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HWND
user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.IsWindowEnabled.argtypes = [wintypes.HWND]
user32.IsWindowEnabled.restype = wintypes.BOOL
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL
user32.GetTopWindow.argtypes = [wintypes.HWND]
user32.GetTopWindow.restype = wintypes.HWND
user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetWindow.restype = wintypes.HWND
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.BringWindowToTop.argtypes = [wintypes.HWND]
user32.BringWindowToTop.restype = wintypes.BOOL
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.AttachThreadInput.restype = wintypes.BOOL
_get_window_long_ptr = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
_get_window_long_ptr.argtypes = [wintypes.HWND, ctypes.c_int]
_get_window_long_ptr.restype = ctypes.c_ssize_t
if dwmapi is not None:
    dwmapi.DwmGetWindowAttribute.argtypes = [
        wintypes.HWND,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
kernel32.GetCurrentProcess.argtypes = []
kernel32.GetCurrentProcess.restype = wintypes.HANDLE
kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = wintypes.DWORD


@lru_cache(maxsize=1)
def is_current_process_elevated() -> bool:
    """Return True if Local Skydive itself holds an elevated (Administrator) Windows token."""
    tok = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(tok)
    ):
        return False
    try:
        elev = TOKEN_ELEVATION()
        ret_len = wintypes.DWORD()
        if advapi32.GetTokenInformation(
            tok,
            TOKEN_ELEVATION_CLASS,
            ctypes.byref(elev),
            ctypes.sizeof(elev),
            ctypes.byref(ret_len),
        ):
            return bool(elev.TokenIsElevated)
        return False
    finally:
        kernel32.CloseHandle(tok)


def _get_process_info(pid: int) -> tuple[str, bool]:
    """Return (process_basename, is_elevated) for a Windows PID."""
    if pid <= 0:
        return "", False
    proc_handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not proc_handle:
        err = ctypes.get_last_error()
        # Access denied on OpenProcess for a live window implies an elevated/protected process
        return "", (err == ERROR_ACCESS_DENIED)
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        name = ""
        if kernel32.QueryFullProcessImageNameW(proc_handle, 0, buf, ctypes.byref(size)):
            name = os.path.basename(buf.value)

        elevated = False
        tok = wintypes.HANDLE()
        if advapi32.OpenProcessToken(proc_handle, TOKEN_QUERY, ctypes.byref(tok)):
            try:
                elev = TOKEN_ELEVATION()
                ret_len = wintypes.DWORD()
                if advapi32.GetTokenInformation(
                    tok,
                    TOKEN_ELEVATION_CLASS,
                    ctypes.byref(elev),
                    ctypes.sizeof(elev),
                    ctypes.byref(ret_len),
                ):
                    elevated = bool(elev.TokenIsElevated)
            finally:
                kernel32.CloseHandle(tok)
        elif ctypes.get_last_error() == ERROR_ACCESS_DENIED:
            # For same-user High-IL processes (e.g. Task Manager), OpenProcess(LIMITED) succeeds
            # while OpenProcessToken(TOKEN_QUERY) returns ERROR_ACCESS_DENIED under UIPI.
            elevated = True
        return name, elevated
    finally:
        kernel32.CloseHandle(proc_handle)


def _window_context_for_hwnd(
    hwnd: int,
    *,
    include_uia: bool = False,
    uia_timeout_ms: int = 150,
    max_elements: int = 55,
) -> WindowContext:
    if not hwnd:
        return WindowContext()

    title_len = user32.GetWindowTextLengthW(hwnd)
    title_buf = ctypes.create_unicode_buffer(title_len + 1)
    user32.GetWindowTextW(hwnd, title_buf, title_len + 1)
    title = title_buf.value

    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    proc_name, is_elevated = _get_process_info(int(pid.value))

    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    win_rect = (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))

    elements: list[dict[str, object]] = []
    if include_uia and not is_elevated and int(pid.value) != os.getpid():
        elements = _try_collect_uia_elements(hwnd, timeout_ms=uia_timeout_ms, limit=max_elements)

    return WindowContext(
        hwnd=int(hwnd),
        title=title,
        process_name=proc_name,
        pid=int(pid.value),
        is_elevated=is_elevated,
        rect=win_rect,
        ui_elements=elements,
    )


def get_foreground_window_context(
    include_uia: bool = False,
    uia_timeout_ms: int = 150,
    max_elements: int = 55,
) -> WindowContext:
    """Inspect the active foreground Windows window quickly (<5ms without UIA)."""
    hwnd = int(user32.GetForegroundWindow() or 0)
    return _window_context_for_hwnd(
        hwnd,
        include_uia=include_uia,
        uia_timeout_ms=uia_timeout_ms,
        max_elements=max_elements,
    )


def get_window_pid(hwnd: int) -> int:
    """Return the Windows PID owning `hwnd`, or 0 if unavailable."""
    if hwnd <= 0:
        return 0
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def is_window_cloaked(hwnd: int) -> bool:
    """Return True if a top-level window is DWM-cloaked (e.g. suspended UWP app or other desktop)."""
    if hwnd <= 0 or dwmapi is None:
        return False
    try:
        cloaked = wintypes.DWORD(0)
        hr = dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd),
            DWMWA_CLOAKED,
            ctypes.byref(cloaked),
            ctypes.sizeof(cloaked),
        )
        return hr == 0 and bool(cloaked.value)
    except Exception:
        return False


def _window_class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(128)
    n = user32.GetClassNameW(hwnd, buf, len(buf))
    return buf.value[:n] if n > 0 else ""


def is_usable_external_window(
    hwnd: int,
    exclude_pid: int | None = None,
    *,
    allow_shell: bool = False,
) -> bool:
    """Return True if `hwnd` is a visible, non-cloaked, interactive external top-level window."""
    exclude = os.getpid() if exclude_pid is None else int(exclude_pid)
    if hwnd <= 0 or not user32.IsWindow(hwnd):
        return False
    if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd) or not user32.IsWindowEnabled(hwnd):
        return False
    pid = get_window_pid(hwnd)
    if pid <= 0 or (exclude > 0 and pid == exclude):
        return False
    if is_window_cloaked(hwnd):
        return False
    ex = int(_get_window_long_ptr(wintypes.HWND(hwnd), GWL_EXSTYLE))
    if ex & (WS_EX_TRANSPARENT | WS_EX_NOACTIVATE):
        return False
    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return False
    w = int(rect.right) - int(rect.left)
    h = int(rect.bottom) - int(rect.top)
    if w <= 0 or h <= 0:
        return False
    cls = _window_class_name(hwnd)
    if allow_shell:
        return cls in _DESKTOP_FALLBACK_CLASSES
    if ex & WS_EX_TOOLWINDOW:
        return False
    if cls in _SHELL_CHROME_CLASSES:
        return False
    if w < 40 or h < 40:
        return False
    return not (cls == "Windows.UI.Core.CoreWindow" and user32.GetWindowTextLengthW(hwnd) <= 0)


_is_usable_external_window = is_usable_external_window


def _collect_external_window_candidates(
    exclude_pid: int,
    *,
    preferred_hwnd: int = 0,
    max_apps: int = 4,
) -> tuple[list[int], list[int]]:
    """Collect ordered `(app_candidates, desktop_fallbacks)` in Win32 Z-order.

    Prefers a valid `preferred_hwnd`, then normal (non-topmost) desktop windows before unrelated
    external `WS_EX_TOPMOST` overlays. Desktop fallbacks prefer `Progman`/`WorkerW` over
    `Shell_TrayWnd` (which may be auto-hidden).
    """
    normal_apps: list[int] = []
    topmost_apps: list[int] = []
    desktop_by_class: dict[str, int] = {}
    seen_hwnds: set[int] = set()

    if preferred_hwnd > 0 and is_usable_external_window(preferred_hwnd, exclude_pid, allow_shell=False):
        pref = int(preferred_hwnd)
        normal_apps.append(pref)
        seen_hwnds.add(pref)

    cur = int(user32.GetTopWindow(None) or 0)
    seen = 0
    while cur and seen < 500:
        seen += 1
        if cur not in seen_hwnds:
            if is_usable_external_window(cur, exclude_pid, allow_shell=False):
                ex = int(_get_window_long_ptr(wintypes.HWND(cur), GWL_EXSTYLE))
                if ex & WS_EX_TOPMOST:
                    if len(topmost_apps) < max_apps:
                        topmost_apps.append(cur)
                elif len(normal_apps) < max_apps:
                    normal_apps.append(cur)
                seen_hwnds.add(cur)
            elif is_usable_external_window(cur, exclude_pid, allow_shell=True):
                cls = _window_class_name(cur)
                if cls in _DESKTOP_FALLBACK_CLASSES and cls not in desktop_by_class:
                    desktop_by_class[cls] = cur
        if len(normal_apps) >= max_apps and "Progman" in desktop_by_class:
            break
        cur = int(user32.GetWindow(cur, GW_HWNDNEXT) or 0)

    apps = (normal_apps + topmost_apps)[:max_apps]
    fallbacks = [desktop_by_class[cls] for cls in _DESKTOP_FALLBACK_ORDER if cls in desktop_by_class]
    return apps, fallbacks


def find_top_external_window(
    exclude_pid: int | None = None,
    *,
    preferred_hwnd: int = 0,
) -> int:
    """Find the topmost visible, non-cloaked desktop window outside `exclude_pid` in Z-order."""
    exclude = os.getpid() if exclude_pid is None else int(exclude_pid)
    if preferred_hwnd > 0 and is_usable_external_window(preferred_hwnd, exclude, allow_shell=False):
        return int(preferred_hwnd)
    apps, fallbacks = _collect_external_window_candidates(
        exclude, preferred_hwnd=0, max_apps=1
    )
    if apps:
        return apps[0]
    if fallbacks:
        return fallbacks[0]
    return 0


def yield_foreground_from_own_process(
    own_pid: int | None = None,
    *,
    preferred_hwnd: int = 0,
    timeout_s: float = 0.2,
) -> int:
    """If our own process currently holds foreground focus, yield focus back to the top external app.

    Returns the external foreground HWND (>0) if focus is outside `own_pid`, or 0 if unable to yield.
    """
    own = os.getpid() if own_pid is None else int(own_pid)
    fg = int(user32.GetForegroundWindow() or 0)
    if fg > 0 and get_window_pid(fg) != own:
        return fg

    apps, fallbacks = _collect_external_window_candidates(
        own, preferred_hwnd=preferred_hwnd, max_apps=4
    )
    candidates: list[int] = list(apps) + list(fallbacks)
    if not candidates:
        return 0

    deadline = time.monotonic() + max(0.05, timeout_s)
    tried: set[int] = set()
    idx = 0
    while idx < len(candidates):
        target = candidates[idx]
        idx += 1
        if target in tried or target <= 0:
            continue
        tried.add(target)
        remaining = max(0.04, min(0.12, deadline - time.monotonic()))
        if restore_foreground_window(target, timeout_s=remaining):
            return target
        cur_fg = int(user32.GetForegroundWindow() or 0)
        if cur_fg > 0 and get_window_pid(cur_fg) != own:
            return cur_fg
        # If the top app refused activation because it is elevated (UIPI), deactivate our HUD via
        # desktop fallback next instead of raising a lower background window on top of it.
        if target in apps:
            _, is_elev = _get_process_info(get_window_pid(target))
            if is_elev and fallbacks:
                candidates = fallbacks
                idx = 0
                continue
        if time.monotonic() >= deadline:
            break
    cur_fg = int(user32.GetForegroundWindow() or 0)
    if cur_fg > 0 and get_window_pid(cur_fg) != own:
        return cur_fg
    return 0


def get_window_context_at_point(
    px: int, py: int, *, exclude_pid: int | None = None
) -> WindowContext:
    """Inspect the top-level window located directly beneath physical screen point (px, py)."""
    child_hwnd = user32.WindowFromPoint(wintypes.POINT(int(px), int(py)))
    if child_hwnd:
        root_hwnd = int(user32.GetAncestor(child_hwnd, GA_ROOT) or child_hwnd)
        if exclude_pid is None or get_window_pid(root_hwnd) != exclude_pid:
            return _window_context_for_hwnd(root_hwnd, include_uia=False)
    elif exclude_pid is None:
        return WindowContext()

    # Walk Z-order when skipping windows owned by `exclude_pid` (e.g. Local Skydive's own HUD)
    cur = int(user32.GetTopWindow(None) or 0)
    seen = 0
    while cur and seen < 500:
        seen += 1
        if (
            user32.IsWindowVisible(cur)
            and not user32.IsIconic(cur)
            and user32.IsWindowEnabled(cur)
            and get_window_pid(cur) != exclude_pid
            and not is_window_cloaked(cur)
        ):
            ex = int(_get_window_long_ptr(wintypes.HWND(cur), GWL_EXSTYLE))
            if not (ex & (WS_EX_TRANSPARENT | WS_EX_NOACTIVATE)):
                rect = wintypes.RECT()
                if (
                    user32.GetWindowRect(cur, ctypes.byref(rect))
                    and rect.left <= px < rect.right
                    and rect.top <= py < rect.bottom
                ):
                    return _window_context_for_hwnd(cur, include_uia=False)
        cur = int(user32.GetWindow(cur, GW_HWNDNEXT) or 0)
    return WindowContext()


def restore_foreground_window(hwnd: int, timeout_s: float = 0.25) -> bool:
    """Restore Windows foreground focus to `hwnd` (e.g. after a ConfirmationCard closes)."""
    if hwnd <= 0 or not user32.IsWindow(hwnd):
        return False
    if int(user32.GetForegroundWindow() or 0) == hwnd:
        return True

    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)

    user32.SetForegroundWindow(hwnd)
    if int(user32.GetForegroundWindow() or 0) != hwnd:
        # Attach briefly to the current foreground thread (often our own ConfirmationCard GUI thread)
        # so Windows reliably transfers foreground activation back to the original target window.
        fg_hwnd = int(user32.GetForegroundWindow() or 0)
        cur_tid = int(kernel32.GetCurrentThreadId())
        fg_tid = int(user32.GetWindowThreadProcessId(fg_hwnd, None)) if fg_hwnd else 0
        target_tid = int(user32.GetWindowThreadProcessId(hwnd, None))
        attached_fg = False
        attached_target = False
        try:
            if fg_tid and fg_tid != cur_tid:
                attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
            if target_tid and target_tid != cur_tid and target_tid != fg_tid:
                attached_target = bool(user32.AttachThreadInput(cur_tid, target_tid, True))
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached_target:
                user32.AttachThreadInput(cur_tid, target_tid, False)
            if attached_fg:
                user32.AttachThreadInput(cur_tid, fg_tid, False)

    deadline = time.monotonic() + max(0.02, timeout_s)
    while time.monotonic() < deadline:
        if int(user32.GetForegroundWindow() or 0) == hwnd:
            time.sleep(0.015)
            return True
        time.sleep(0.01)
    if int(user32.GetForegroundWindow() or 0) == hwnd:
        time.sleep(0.015)
        return True
    return False


_UIA_CONTAINER_TYPES = frozenset({50030, 50032, 50033})  # Document, Window, Pane
_UIA_TOP_CONTAINER_TYPES = frozenset({50030, 50032})  # Document, Window
UIA_ROW_CONTAINER_TYPES = frozenset({50007, 50024, 50029})  # ListItem, TreeItem, DataItem
UIA_CONTROL_TYPE_NAMES: dict[int, str] = {
    50000: "Button",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50006: "Image",
    50007: "ListItem",
    50011: "MenuItem",
    50013: "RadioButton",
    50019: "TabItem",
    50020: "Text",
    50024: "TreeItem",
    50029: "DataItem",
    50031: "SplitButton",
    50035: "HeaderItem",
}
_UIA_INTERACTIVE_TYPES = frozenset(
    {
        50000,  # Button
        50002,  # CheckBox
        50003,  # ComboBox
        50004,  # Edit
        50005,  # Hyperlink
        50007,  # ListItem
        50011,  # MenuItem
        50013,  # RadioButton
        50019,  # TabItem
        50024,  # TreeItem
        50029,  # DataItem
    }
)
_UIA_TEXT_TYPES = frozenset(
    {
        50020,  # Text
        50035,  # HeaderItem
    }
)


def _create_uia_client(timeout_ms: int = 150):
    """Create a Windows UIA COM client, preferring IUIAutomation2 with bounded COM timeouts."""
    import comtypes.client

    global _UIA_MODULE
    if _UIA_MODULE is None:
        _UIA_MODULE = comtypes.client.GetModule("UIAutomationCore.dll")
    uia_mod = _UIA_MODULE
    if hasattr(uia_mod, "IUIAutomation2"):
        try:
            uia2 = comtypes.client.CreateObject(
                "{e22ad333-b25f-460c-83d0-0581107395c9}",
                interface=uia_mod.IUIAutomation2,
            )
            clamped = max(50, int(timeout_ms))
            uia2.TransactionTimeout = clamped
            uia2.ConnectionTimeout = clamped
            return uia2
        except Exception:
            pass
    return comtypes.client.CreateObject(
        "{ff48dba4-60ef-4201-aa87-54103eef594e}",
        interface=uia_mod.IUIAutomation,
    )


def _extract_uia_node(node) -> dict[str, object] | None:
    try:
        name = str(node.CurrentName or "").strip()
    except Exception:
        name = ""
    try:
        ctype = int(node.CurrentControlType)
    except Exception:
        ctype = 0
    try:
        r = node.CurrentBoundingRectangle
        rect = (int(r.left), int(r.top), int(r.right), int(r.bottom))
    except Exception:
        rect = (0, 0, 0, 0)
    if rect[2] <= rect[0] or rect[3] <= rect[1]:
        return None
    return {
        "name": name[:120],
        "type": ctype,
        "cx": (rect[0] + rect[2]) // 2,
        "cy": (rect[1] + rect[3]) // 2,
        "rect": rect,
    }


def _attach_enclosing_row_container(uia, elem, info: dict[str, object]) -> dict[str, object]:
    """If `info` is a nested sub-control inside a wider ListItem/TreeItem/DataItem, attach `container`."""
    ctype = int(info.get("type", 0) or 0)
    if ctype in UIA_ROW_CONTAINER_TYPES:
        return info
    rect = info.get("rect")
    if not (isinstance(rect, tuple) and len(rect) == 4):
        return info
    leaf_w = int(rect[2]) - int(rect[0])
    try:
        walker = uia.ControlViewWalker
        cur = elem
        for _ in range(10):
            parent = walker.GetParentElement(cur)
            if not parent:
                break
            pinfo = _extract_uia_node(parent)
            if pinfo is not None:
                ptype = int(pinfo.get("type", 0) or 0)
                if ptype in _UIA_TOP_CONTAINER_TYPES:
                    break
                if ptype in UIA_ROW_CONTAINER_TYPES:
                    prect = pinfo.get("rect")
                    if isinstance(prect, tuple) and len(prect) == 4:
                        pw = int(prect[2]) - int(prect[0])
                        if pw > leaf_w:
                            enriched = dict(info)
                            enriched["container"] = pinfo
                            return enriched
                    break
            cur = parent
    except Exception:
        pass
    return info


def _probe_uia_point_with_client(uia, px: int, py: int) -> dict[str, object] | None:
    elem = uia.ElementFromPoint(wintypes.POINT(int(px), int(py)))
    if not elem:
        return None
    leaf = _extract_uia_node(elem)
    if leaf is not None and leaf["name"]:
        return _attach_enclosing_row_container(uia, elem, leaf)

    # Walk up to 2 non-container ancestors (e.g. icon/span inside a Button/MenuItem)
    walker = uia.ControlViewWalker
    cur = elem
    for _ in range(2):
        parent = walker.GetParentElement(cur)
        if not parent:
            break
        pinfo = _extract_uia_node(parent)
        if pinfo is None:
            cur = parent
            continue
        if int(pinfo["type"]) in _UIA_CONTAINER_TYPES:
            break
        if pinfo["name"]:
            return _attach_enclosing_row_container(uia, parent, pinfo)
        if leaf is None:
            leaf = pinfo
        cur = parent
    if leaf is not None:
        return _attach_enclosing_row_container(uia, elem, leaf)
    return None


def get_uia_element_at_point(px: int, py: int, timeout_ms: int = 150) -> dict[str, object] | None:
    """Best-effort, timeout-bounded UI Automation element metadata & rect beneath (px, py)."""
    try:
        import comtypes

        comtypes.CoInitialize()
        try:
            uia = _create_uia_client(timeout_ms=timeout_ms)
            return _probe_uia_point_with_client(uia, px, py)
        finally:
            comtypes.CoUninitialize()
    except Exception:
        return None


def probe_uia_elements_at_points(
    points: Sequence[tuple[int, int]], timeout_ms: int = 140
) -> list[dict[str, object] | None]:
    """Probe multiple screen points using one shared UIA COM client within a strict time budget."""
    if not points:
        return []
    deadline = time.monotonic() + max(0.04, timeout_ms / 1000.0)
    results: list[dict[str, object] | None] = [None] * len(points)
    try:
        import comtypes

        comtypes.CoInitialize()
        try:
            uia = _create_uia_client(timeout_ms=timeout_ms)
            for idx, (px, py) in enumerate(points):
                if idx > 0 and time.monotonic() >= deadline:
                    break
                try:
                    results[idx] = _probe_uia_point_with_client(uia, int(px), int(py))
                except Exception:
                    results[idx] = None
        finally:
            comtypes.CoUninitialize()
    except Exception:
        return results
    return results


def get_uia_element_name_at_point(px: int, py: int, timeout_ms: int = 150) -> str:
    """Best-effort, timeout-bounded UI Automation element name beneath physical point (px, py)."""
    info = get_uia_element_at_point(px, py, timeout_ms=timeout_ms)
    if not info:
        return ""
    return str(info.get("name", "") or "").strip()


def get_focused_uia_input_state(timeout_ms: int = 35) -> tuple[int, bool, str | None]:
    """Return `(control_type, is_password, value_or_none)` for the focused UIA control.

    Fast (~1-3ms warm) and strictly timeout-bounded so typing/safety checks never stall the loop.
    """
    try:
        import comtypes

        comtypes.CoInitialize()
        try:
            uia = _create_uia_client(timeout_ms=timeout_ms)
            focused = uia.GetFocusedElement()
            if not focused:
                return 0, False, None
            ctype = int(focused.CurrentControlType or 0)
            try:
                is_password = bool(focused.CurrentIsPassword)
            except Exception:
                is_password = False
            val: str | None = None
            if not is_password and ctype in {50004, 50003}:  # Edit, ComboBox
                try:
                    raw_pat = focused.GetCurrentPattern(10002)  # UIA_ValuePatternId
                    if raw_pat and _UIA_MODULE is not None:
                        val_pat = raw_pat.QueryInterface(_UIA_MODULE.IUIAutomationValuePattern)
                        val = str(val_pat.CurrentValue or "")
                except Exception:
                    val = None
            return ctype, is_password, val
        finally:
            comtypes.CoUninitialize()
    except Exception:
        return 0, False, None


def get_focused_uia_control_type(timeout_ms: int = 45) -> int:
    """Return the UIA ControlType ID of the currently keyboard-focused control (e.g. 50004=Edit), or 0."""
    ctype, _, _ = get_focused_uia_input_state(timeout_ms=timeout_ms)
    return ctype


def _try_collect_uia_elements(
    hwnd: int, timeout_ms: int = 150, limit: int = 55
) -> list[dict[str, object]]:
    """Best-effort, strictly time-bounded BFS Windows UI Automation element list (controls + text)."""
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    interactive_limit = max(1, min(limit, max(35, limit - 15)))
    text_limit = max(0, limit - interactive_limit)
    interactive: list[dict[str, object]] = []
    texts: list[dict[str, object]] = []
    try:
        import comtypes

        comtypes.CoInitialize()
        try:
            uia = _create_uia_client(timeout_ms=timeout_ms)
            root = uia.ElementFromHandle(hwnd)
            if not root:
                return []
            # Walk shallow-to-deep via BFS TreeWalker with strict deadline so real-time loop never stalls
            walker = uia.ControlViewWalker
            queue = deque([(root, 0)])
            while (
                queue
                and (len(interactive) < interactive_limit or len(texts) < text_limit)
                and time.monotonic() < deadline
            ):
                elem, depth = queue.popleft()
                if depth > 7:
                    continue
                try:
                    name = (elem.CurrentName or "").strip()
                    ctype = int(elem.CurrentControlType)
                    is_offscreen = bool(elem.CurrentIsOffscreen)
                    if name and not is_offscreen:
                        if ctype in _UIA_INTERACTIVE_TYPES and len(interactive) < interactive_limit:
                            r = elem.CurrentBoundingRectangle
                            if r.right > r.left and r.bottom > r.top:
                                interactive.append(
                                    {
                                        "name": name[:80],
                                        "type": ctype,
                                        "cx": (int(r.left) + int(r.right)) // 2,
                                        "cy": (int(r.top) + int(r.bottom)) // 2,
                                        "rect": (int(r.left), int(r.top), int(r.right), int(r.bottom)),
                                    }
                                )
                        elif ctype in _UIA_TEXT_TYPES and len(texts) < text_limit:
                            r = elem.CurrentBoundingRectangle
                            if r.right > r.left and r.bottom > r.top:
                                texts.append(
                                    {
                                        "name": name[:120],
                                        "type": ctype,
                                        "cx": (int(r.left) + int(r.right)) // 2,
                                        "cy": (int(r.top) + int(r.bottom)) // 2,
                                        "rect": (int(r.left), int(r.top), int(r.right), int(r.bottom)),
                                    }
                                )
                    if depth < 7:
                        child = walker.GetFirstChildElement(elem)
                        sibling_count = 0
                        while child and sibling_count < 35 and time.monotonic() < deadline:
                            queue.append((child, depth + 1))
                            sibling_count += 1
                            child = walker.GetNextSiblingElement(child)
                except Exception:
                    continue
        finally:
            comtypes.CoUninitialize()
    except Exception:
        return []
    return interactive + texts
