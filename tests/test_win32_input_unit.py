"""Non-intrusive unit tests for Win32 key resolution, cursor inspection, and foreground window info."""

from __future__ import annotations

import pytest

from local_skydive.control.win32_input import (
    enable_per_monitor_dpi_awareness,
    get_cursor_position,
    resolve_vk,
)
from local_skydive.control.window_info import get_foreground_window_context


def test_resolve_vk_standard_keys_and_invalid_key() -> None:
    assert resolve_vk("enter") == 0x0D
    assert resolve_vk("ctrl") == 0x11
    assert resolve_vk("esc") == 0x1B
    assert resolve_vk("win") == 0x5B
    assert resolve_vk("a") == ord("A")
    assert resolve_vk("9") == ord("9")
    assert resolve_vk("F12") == 0x7B

    with pytest.raises(ValueError):
        resolve_vk("not_a_real_key_name")


def test_dpi_awareness_cursor_and_foreground_window_query() -> None:
    enable_per_monitor_dpi_awareness()
    x, y = get_cursor_position()
    assert isinstance(x, int) and isinstance(y, int)

    win = get_foreground_window_context(include_uia=False)
    assert isinstance(win.title, str)
    assert isinstance(win.process_name, str)
    assert len(win.rect) == 4
