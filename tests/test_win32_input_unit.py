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
        "left_windows": 0x5B,
        "left_command": 0x5B,
        "cmd_l": 0x5B,
        "left_option": 0x12,
        "numpad_0": 0x60,
        "numpad_9": 0x69,
        "f24": 0x87,
    }
    for alias, vk in expected.items():
        assert resolve_vk(alias) == vk, f"Mismatch for alias {alias!r}"

    # Verify ActionSpec normalizes chord strings inside lists and preserves space/'+' keys
    from local_skydive.models import ActionSpec, ActionType

    assert ActionSpec(type=ActionType.HOTKEY, keys=["ctrl+c"]).keys == ["ctrl", "c"]
    assert ActionSpec(type=ActionType.HOTKEY, keys=["ctrl++"]).keys == ["ctrl", "+"]
    assert ActionSpec(type=ActionType.HOTKEY, keys=["ctrl", " "]).keys == ["ctrl", " "]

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

    # 4. CRLF in type_text sends a single Enter (not double Enter from \r + \n)
    enter_count = 0
    unicode_scans: list[int] = []

    def fake_send_crlf(inputs):
        nonlocal enter_count
        for inp in inputs:
            if inp.ki.wVk == 0x0D and not (inp.ki.dwFlags & KEYEVENTF_KEYUP):
                enter_count += 1
            elif inp.ki.wVk == 0 and not (inp.ki.dwFlags & KEYEVENTF_KEYUP):
                unicode_scans.append(int(inp.ki.wScan))
        return len(inputs)

    monkeypatch.setattr(win32_input, "_send_inputs", fake_send_crlf)
    ctrl.config.typing_delay_ms = 0
    ctrl.type_text("a\r\nb", press_enter=False)
    assert enter_count == 1
    assert unicode_scans == [ord("a"), ord("b")]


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


def test_move_to_detects_frozen_cursor_and_emits_only_verified_os_positions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from local_skydive.config import ControlConfig
    from local_skydive.vision.coordinates import CoordinateMapper

    mapper = CoordinateMapper.full_screen(1920, 1080)
    monkeypatch.setattr(win32_input, "_send_inputs", lambda inputs: len(inputs))

    # 1. Frozen cursor (e.g. UIPI on elevated window): move_to returns False and emits ZERO ghost steps!
    ghost_steps: list[tuple[int, int]] = []
    ctrl_frozen = Win32Controller(
        config=ControlConfig(speed_mode="default", pointer_speed=2.5),
        on_cursor_step=lambda x, y: ghost_steps.append((x, y)),
        cursor_pos_getter=lambda: (100, 100),
    )
    assert ctrl_frozen.move_to(800, 600, mapper, smooth=True) is False
    assert "frozen" in ctrl_frozen.last_error.lower() or "did not" in ctrl_frozen.last_error.lower()
    assert ghost_steps == []

    # Same in fastest snap mode: returns False with zero ghost divergence!
    ctrl_fast_frozen = Win32Controller(
        config=ControlConfig(speed_mode="fastest"),
        on_cursor_step=lambda x, y: ghost_steps.append((x, y)),
        cursor_pos_getter=lambda: (100, 100),
    )
    assert ctrl_fast_frozen.move_to(800, 600, mapper, smooth=True) is False
    assert ghost_steps == []

    # 2. Live cursor moving: emits ONLY actual OS positions reported by cursor_pos_getter!
    pos = [100, 100]

    def fake_send_move(inputs):
        for inp in inputs:
            if inp.type == win32_input.INPUT_MOUSE:
                pos[0] = round(inp.mi.dx * 1919 / 65535)
                pos[1] = round(inp.mi.dy * 1079 / 65535)
        return len(inputs)

    monkeypatch.setattr(win32_input, "_send_inputs", fake_send_move)
    real_steps: list[tuple[int, int]] = []
    ctrl_ok = Win32Controller(
        config=ControlConfig(speed_mode="fastest"),
        on_cursor_step=lambda x, y: real_steps.append((x, y)),
        cursor_pos_getter=lambda: (pos[0], pos[1]),
    )
    assert ctrl_ok.move_to(900, 500, mapper, smooth=True) is True
    assert real_steps == [(900, 500)]


def test_type_text_hybrid_clipboard_paste_tab_split_scancodes_and_unicode_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from local_skydive.config import ControlConfig

    staged: list[str] = []
    restored: list[int] = []
    vk_events: list[tuple[int, int, bool]] = []

    def fake_send(inputs):
        for inp in inputs:
            vk_events.append((int(inp.ki.wVk), int(inp.ki.wScan), bool(inp.ki.dwFlags & KEYEVENTF_KEYUP)))
        return len(inputs)

    monkeypatch.setattr(win32_input, "_send_inputs", fake_send)
    monkeypatch.setattr(win32_input, "_foreground_process_name", lambda: "notepad.exe")
    monkeypatch.setattr(
        win32_input._clipboard_paste_mgr,
        "stage_text",
        lambda txt: (staged.append(txt), len(staged))[1],
    )
    monkeypatch.setattr(
        win32_input._clipboard_paste_mgr,
        "schedule_restore",
        lambda seq, delay_s=0.35: restored.append(seq),
    )

    # 1. Multi-char text with Tab splits into 2 fast clipboard pastes separated by real Tab + hardware scan codes!
    ctrl = Win32Controller(ControlConfig(use_clipboard_paste=True, typing_delay_ms=0))
    assert ctrl.type_text("andrew@openai.com\tHey Andrew, check out Skydive!", press_enter=True) is True
    assert staged == ["andrew@openai.com", "Hey Andrew, check out Skydive!"]
    assert restored == [1, 2]
    # Ctrl+V sent twice, Tab once, Enter once — all with hardware wScan > 0!
    vks_down = [(vk, scan) for vk, scan, is_up in vk_events if not is_up]
    assert (0x09, win32_input._vk_to_scancode(0x09)) in vks_down  # Tab
    assert (0x0D, win32_input._vk_to_scancode(0x0D)) in vks_down  # Enter
    assert any(vk == 0x11 and scan > 0 for vk, scan in vks_down)  # Ctrl with real scan code

    # 2. When clipboard holds non-text data (stage_text returns None), gracefully falls back to Unicode typing!
    staged.clear()
    vk_events.clear()
    monkeypatch.setattr(win32_input._clipboard_paste_mgr, "stage_text", lambda _txt: None)
    assert ctrl.type_text("Skydive!", press_enter=False) is True
    unicode_chars = [chr(scan) for vk, scan, is_up in vk_events if vk == 0 and not is_up]
    assert "".join(unicode_chars) == "Skydive!"


def test_type_text_password_bypass_nopaste_recovery_surrogate_pairs_and_ole_clipboard_safety(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from local_skydive.config import ControlConfig

    staged: list[str] = []
    batches: list[list[tuple[int, int, bool]]] = []

    def fake_send(inputs):
        batches.append(
            [(int(inp.ki.wVk), int(inp.ki.wScan), bool(inp.ki.dwFlags & KEYEVENTF_KEYUP)) for inp in inputs]
        )
        return len(inputs)

    monkeypatch.setattr(win32_input, "_send_inputs", fake_send)
    monkeypatch.setattr(win32_input, "_foreground_process_name", lambda: "chrome.exe")
    monkeypatch.setattr(
        win32_input._clipboard_paste_mgr,
        "stage_text",
        lambda txt: (staged.append(txt), len(staged))[1],
    )
    monkeypatch.setattr(
        win32_input._clipboard_paste_mgr,
        "schedule_restore",
        lambda seq, delay_s=0.50: None,
    )

    # 1. Password field (is_password=True) MUST bypass clipboard entirely and type via Unicode!
    ctrl_pw = Win32Controller(
        ControlConfig(use_clipboard_paste=True, typing_delay_ms=0),
        focused_input_state_getter=lambda: (50004, True, None),
    )
    assert ctrl_pw.type_text("MySecretPass!", press_enter=False) is True
    assert staged == []
    typed_pw = "".join(
        chr(scan) for batch in batches for vk, scan, is_up in batch if vk == 0 and not is_up
    )
    assert typed_pw == "MySecretPass!"

    # 2. Paste-blocked Edit control (ValuePattern unchanged before & after Ctrl+V) automatically
    #    recovers by falling back to Unicode typing!
    staged.clear()
    batches.clear()
    ctrl_np = Win32Controller(
        ControlConfig(use_clipboard_paste=True, typing_delay_ms=0),
        focused_input_state_getter=lambda: (50004, False, "existing"),
    )
    assert ctrl_np.type_text("NoPaste99!", press_enter=False) is True
    assert staged == ["NoPaste99!"]
    typed_np = "".join(
        chr(scan) for batch in batches for vk, scan, is_up in batch if vk == 0 and not is_up
    )
    assert typed_np == "NoPaste99!"

    # 3. Non-BMP surrogate-pair emoji (🚀) sends both UTF-16 code units DOWN together, then UP together!
    batches.clear()
    ctrl_emoji = Win32Controller(
        ControlConfig(use_clipboard_paste=False, typing_delay_ms=10),
        focused_input_state_getter=lambda: (0, False, None),
    )
    assert ctrl_emoji.type_text("🚀", press_enter=False) is True
    assert len(batches) == 2
    assert len(batches[0]) == 2 and all(not is_up for _, _, is_up in batches[0])
    assert len(batches[1]) == 2 and all(is_up for _, _, is_up in batches[1])

    # 4. Terminal processes (Windows Terminal / PowerShell) skip Ctrl+V paste and use Unicode typing
    staged.clear()
    batches.clear()
    monkeypatch.setattr(win32_input, "_foreground_process_name", lambda: "windowsterminal.exe")
    ctrl_wt = Win32Controller(
        ControlConfig(use_clipboard_paste=True, typing_delay_ms=0),
        focused_input_state_getter=lambda: (0, False, None),
    )
    assert ctrl_wt.type_text("echo hello", press_enter=False) is True
    assert staged == []
    assert "".join(chr(s) for b in batches for vk, s, u in b if vk == 0 and not u) == "echo hello"

    # 5. Live clipboard snapshot skips stale OLE COM pointers (DataObject / Ole Private Data)
    #    and 0-byte tags while refusing to touch binary PNG/embedded objects!
    cf_dataobj = int(win32_input.user32.RegisterClipboardFormatW("DataObject"))
    cf_olepriv = int(win32_input.user32.RegisterClipboardFormatW("Ole Private Data"))
    cf_png = int(win32_input.user32.RegisterClipboardFormatW("PNG"))
    orig_snap = None
    if win32_input._open_clipboard_with_retry():
        try:
            orig_snap = win32_input._snapshot_text_safe_clipboard()
            win32_input.user32.EmptyClipboard()
            win32_input._set_clipboard_bytes(win32_input.CF_UNICODETEXT, ("SAFE_TEXT\x00").encode("utf-16-le"))
            win32_input._set_clipboard_bytes(cf_dataobj, b"\x01\x02\x03\x04\x05\x06\x07\x08")
            win32_input._set_clipboard_bytes(cf_olepriv, b"\xAA" * 32)
            snap = win32_input._snapshot_text_safe_clipboard()
            assert snap is not None
            snap_fmts = {f for f, _ in snap}
            assert win32_input.CF_UNICODETEXT in snap_fmts
            assert cf_dataobj not in snap_fmts
            assert cf_olepriv not in snap_fmts
            assert win32_input.CF_TEXT not in snap_fmts
            assert win32_input.CF_OEMTEXT not in snap_fmts

            # Binary PNG format must return None so user images are never clobbered
            win32_input.user32.EmptyClipboard()
            win32_input._set_clipboard_bytes(cf_png, b"\x89PNG\r\n\x1a\n")
            assert win32_input._snapshot_text_safe_clipboard() is None
        finally:
            win32_input.user32.EmptyClipboard()
            if orig_snap:
                win32_input._write_history_exclusion_flags()
                for f, raw in orig_snap:
                    win32_input._set_clipboard_bytes(f, raw)
            win32_input.user32.CloseClipboard()


