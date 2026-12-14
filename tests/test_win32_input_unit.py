"""Non-intrusive unit tests for Win32 key resolution, cursor inspection, and foreground window info."""

from __future__ import annotations

import pytest

from local_skydive.config import VoiceConfig
from local_skydive.control.win32_input import (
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
