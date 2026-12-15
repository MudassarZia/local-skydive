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

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION_CLASS = 20
ERROR_ACCESS_DENIED = 5
GA_ROOT = 2
SW_RESTORE = 9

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
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.BringWindowToTop.argtypes = [wintypes.HWND]
user32.BringWindowToTop.restype = wintypes.BOOL
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.AttachThreadInput.restype = wintypes.BOOL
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
    if include_uia and not is_elevated:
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


def get_window_context_at_point(px: int, py: int) -> WindowContext:
    """Inspect the top-level window located directly beneath physical screen point (px, py)."""
    child_hwnd = user32.WindowFromPoint(wintypes.POINT(int(px), int(py)))
    if not child_hwnd:
        return WindowContext()
    root_hwnd = user32.GetAncestor(child_hwnd, GA_ROOT) or child_hwnd
    return _window_context_for_hwnd(int(root_hwnd), include_uia=False)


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
