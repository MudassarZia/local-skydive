"""Windows foreground window inspection, elevation detection, and optional fast UIA grounding."""

from __future__ import annotations

import ctypes
import os
import time
from ctypes import wintypes

from local_skydive.models import WindowContext

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
advapi32 = ctypes.windll.advapi32

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION_CLASS = 20
GA_ROOT = 2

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


def _get_process_info(pid: int) -> tuple[str, bool]:
    """Return (process_basename, is_elevated) for a Windows PID."""
    if pid <= 0:
        return "", False
    proc_handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not proc_handle:
        # Access denied on OpenProcess for a foreground window strongly implies elevated/protected process
        return "", True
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
        return name, elevated
    finally:
        kernel32.CloseHandle(proc_handle)


def _window_context_for_hwnd(
    hwnd: int,
    *,
    include_uia: bool = False,
    uia_timeout_ms: int = 150,
    max_elements: int = 35,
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
    max_elements: int = 35,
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


def _try_collect_uia_elements(
    hwnd: int, timeout_ms: int = 150, limit: int = 35
) -> list[dict[str, object]]:
    """Best-effort, strictly time-bounded Windows UI Automation interactive element list."""
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    results: list[dict[str, object]] = []
    try:
        import comtypes
        import comtypes.client

        comtypes.CoInitialize()
        try:
            global _UIA_MODULE
            if _UIA_MODULE is None:
                _UIA_MODULE = comtypes.client.GetModule("UIAutomationCore.dll")
            uia_mod = _UIA_MODULE
            uia = comtypes.client.CreateObject(
                "{ff48dba4-60ef-4201-aa87-54103eef594e}",
                interface=uia_mod.IUIAutomation,
            )
            root = uia.ElementFromHandle(hwnd)
            if not root:
                return []
            # Walk shallow tree via TreeWalker with strict deadline so real-time loop never stalls
            walker = uia.ControlViewWalker
            stack = [(root, 0)]
            while stack and len(results) < limit and time.monotonic() < deadline:
                elem, depth = stack.pop()
                if depth > 4:
                    continue
                try:
                    name = (elem.CurrentName or "").strip()
                    ctype = int(elem.CurrentControlType)
                    is_offscreen = bool(elem.CurrentIsOffscreen)
                    if name and not is_offscreen and ctype in {
                        50000,  # Button
                        50002,  # CheckBox
                        50003,  # ComboBox
                        50004,  # Edit
                        50005,  # Hyperlink
                        50007,  # ListItem
                        50011,  # MenuItem
                        50013,  # RadioButton
                        50019,  # TabItem
                    }:
                        r = elem.CurrentBoundingRectangle
                        if r.right > r.left and r.bottom > r.top:
                            results.append(
                                {
                                    "name": name[:80],
                                    "type": ctype,
                                    "cx": (int(r.left) + int(r.right)) // 2,
                                    "cy": (int(r.top) + int(r.bottom)) // 2,
                                }
                            )
                    child = walker.GetFirstChildElement(elem)
                    siblings = []
                    while child and len(siblings) < 25 and time.monotonic() < deadline:
                        siblings.append((child, depth + 1))
                        child = walker.GetNextSiblingElement(child)
                    stack.extend(reversed(siblings))
                except Exception:
                    continue
        finally:
            comtypes.CoUninitialize()
    except Exception:
        return []
    return results
