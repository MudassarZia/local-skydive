"""Non-intrusive unit tests for Win32 key resolution, cursor inspection, and foreground window info."""

from __future__ import annotations

import pytest

from local_skydive.config import VoiceConfig
from local_skydive.control import win32_input
from local_skydive.control.win32_input import (
    KEYEVENTF_KEYUP,
    Win32Controller,
    enable_per_monitor_dpi_awareness,
    get_cursor_position,
    resolve_vk,
)
from local_skydive.control.window_info import (
    get_foreground_window_context,
    get_window_context_at_point,
)
from local_skydive.voice.tts import LocalVoiceSpeaker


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
    with pytest.raises(ValueError):
        resolve_vk("😀")


def test_resolve_vk_llm_aliases_and_ctypes_signatures() -> None:
    expected = {
        "windows": 0x5B,
        "command": 0x5B,
        "meta": 0x5B,
        "option": 0x12,
        "opt": 0x12,
        "page_up": 0x21,
        "page-up": 0x21,
        "page_down": 0x22,
        "page-down": 0x22,
        "arrow_up": 0x26,
        "arrow_down": 0x28,
        "arrow_left": 0x25,
        "arrow_right": 0x27,
        "spacebar": 0x20,
        "space_bar": 0x20,
        " ": 0x20,
        "ctrl_l": 0x11,
        "ctrl_r": 0x11,
        "shift_l": 0x10,
        "shift_r": 0x10,
        "alt_l": 0x12,
        "f24": 0x87,
    }
    for alias, vk in expected.items():
        assert resolve_vk(alias) == vk, f"Mismatch for alias {alias!r}"

    # Verify explicit 64-bit-safe ctypes signatures are declared directly in win32_input
    assert win32_input.user32.SendInput.argtypes is not None
    assert win32_input.user32.SendInput.restype is not None
    assert win32_input.user32.SetProcessDpiAwarenessContext.argtypes is not None
    assert win32_input.user32.SetProcessDpiAwarenessContext.restype is not None
    assert win32_input.user32.GetCursorPos.argtypes is not None
    assert win32_input.user32.GetCursorPos.restype is not None
    assert win32_input.user32.VkKeyScanW.argtypes is not None
    assert win32_input.user32.VkKeyScanW.restype is not None


def test_hotkey_releases_pressed_keys_on_abort_or_error_and_handles_unknown_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent_events: list[tuple[int, bool]] = []

    def fake_send(inputs):
        for inp in inputs:
            sent_events.append((int(inp.ki.wVk), bool(inp.ki.dwFlags & KEYEVENTF_KEYUP)))
        return len(inputs)

    monkeypatch.setattr(win32_input, "_send_inputs", fake_send)

    # 1. Unknown key returns False cleanly and injects zero OS key events
    ctrl = Win32Controller()
    assert ctrl.hotkey(["ctrl", "totally_bogus_key"]) is False
    assert sent_events == []

    # 2. Mid-chord abort releases every already-pressed key in reverse order
    abort_after_first = False

    def fake_send_abort(inputs):
        nonlocal abort_after_first
        for inp in inputs:
            is_up = bool(inp.ki.dwFlags & KEYEVENTF_KEYUP)
            sent_events.append((int(inp.ki.wVk), is_up))
            if not is_up:
                abort_after_first = True
        return len(inputs)

    monkeypatch.setattr(win32_input, "_send_inputs", fake_send_abort)
    ctrl_abort = Win32Controller(abort_check=lambda: abort_after_first)
    assert ctrl_abort.hotkey(["ctrl_l", "shift_l", "c"]) is False
    # Ctrl went down, then abort fired -> Ctrl must be released cleanly
    assert sent_events == [(0x11, False), (0x11, True)]

    # 3. Exception raised mid-chord STILL releases all previously pressed keys in reverse order
    sent_events.clear()
    call_count = 0

    def fake_send_boom(inputs):
        nonlocal call_count
        call_count += 1
        if call_count == 3:
            raise RuntimeError("simulated SendInput failure")
        for inp in inputs:
            sent_events.append((int(inp.ki.wVk), bool(inp.ki.dwFlags & KEYEVENTF_KEYUP)))
        return len(inputs)

    monkeypatch.setattr(win32_input, "_send_inputs", fake_send_boom)
    with pytest.raises(RuntimeError):
        ctrl.hotkey(["ctrl", "shift", "p"])
    # Ctrl down, Shift down, boom on 'p' -> finally releases Shift up then Ctrl up!
    assert sent_events == [(0x11, False), (0x10, False), (0x10, True), (0x11, True)]


def test_dpi_awareness_cursor_and_foreground_window_query() -> None:
    enable_per_monitor_dpi_awareness()
    x, y = get_cursor_position()
    assert isinstance(x, int) and isinstance(y, int)

    win = get_foreground_window_context(include_uia=False)
    assert isinstance(win.title, str)
    assert isinstance(win.process_name, str)
    assert len(win.rect) == 4

    pt_win = get_window_context_at_point(x, y)
    assert isinstance(pt_win.title, str)
    assert isinstance(pt_win.process_name, str)


def test_tts_speaker_lazy_starts_after_toggled_on() -> None:
    cfg = VoiceConfig(tts_enabled=False, tts_engine="sapi")
    spk = LocalVoiceSpeaker(cfg)
    spk.start()
    assert spk._thread is None
    try:
        cfg.tts_enabled = True
        spk.speak(" ")  # whitespace ignored
        assert spk._thread is None
        spk.speak("ready")
        assert spk._thread is not None and spk._thread.is_alive()
    finally:
        spk.stop()
