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


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class TOKEN_ELEVATION(ctypes.Structure):
    _fields_ = [("TokenIsElevated", wintypes.DWORD)]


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


def get_foreground_window_context(
    include_uia: bool = False,
    uia_timeout_ms: int = 150,
    max_elements: int = 35,
) -> WindowContext:
    """Inspect the active foreground Windows window quickly (<5ms without UIA)."""
    hwnd = int(user32.GetForegroundWindow())
    if not hwnd:
        return WindowContext()

    title_len = user32.GetWindowTextLengthW(hwnd)
    title_buf = ctypes.create_unicode_buffer(title_len + 1)
    user32.GetWindowTextW(hwnd, title_buf, title_len + 1)
    title = title_buf.value

    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    proc_name, is_elevated = _get_process_info(int(pid.value))

    rect = RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    win_rect = (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))

    elements: list[dict[str, object]] = []
    if include_uia and not is_elevated:
        elements = _try_collect_uia_elements(hwnd, timeout_ms=uia_timeout_ms, limit=max_elements)

    return WindowContext(
        hwnd=hwnd,
        title=title,
        process_name=proc_name,
        pid=int(pid.value),
        is_elevated=is_elevated,
        rect=win_rect,
        ui_elements=elements,
    )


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
            uia_mod = comtypes.client.GetModule("UIAutomationCore.dll")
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
