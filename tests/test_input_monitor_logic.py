"""Unit tests for physical human-override & double-Escape state machine."""

from __future__ import annotations

from local_skydive.safety.input_monitor import (
    VK_ESCAPE,
    VK_LCONTROL,
    VK_LMENU,
    InputMonitorLogic,
)


def test_injected_events_never_trigger_override_or_abort() -> None:
    logic = InputMonitorLogic(mouse_threshold_px=28, double_esc_window_ms=450)
    logic.arm_override_watch((100, 100))

    assert logic.process_mouse_event(500, 500, is_injected=True) is None
    assert logic.process_mouse_event(500, 500, is_injected=True, is_button_down=True) is None
    assert logic.process_key_event(VK_ESCAPE, is_injected=True, now=1.0) is None
    assert logic.process_key_event(VK_ESCAPE, is_injected=True, now=1.1) is None


def test_mouse_jitter_ignored_but_deliberate_move_or_click_triggers_override() -> None:
    logic = InputMonitorLogic(mouse_threshold_px=28, double_esc_window_ms=450)
    logic.arm_override_watch((1000, 1000))

    # Small sensor jitter (<28px) does not interrupt AI
    assert logic.process_mouse_event(1010, 1010, is_injected=False) is None
    assert logic.process_mouse_event(1020, 1015, is_injected=False) is None

    # Physical movement >= 28px triggers instant takeover
    assert logic.process_mouse_event(1035, 1000, is_injected=False) == "human_override"

    # Physical mouse click immediately triggers takeover even with 0px movement
    assert logic.process_mouse_event(1000, 1000, is_injected=False, is_button_down=True) == "human_override"

    # When disarmed, physical mouse movement does nothing
    logic.disarm_override_watch()
    assert logic.process_mouse_event(2000, 2000, is_injected=False) is None


def test_injected_ai_glide_updates_anchor_so_1px_jitter_never_false_triggers() -> None:
    logic = InputMonitorLogic(mouse_threshold_px=28, double_esc_window_ms=450)
    logic.arm_override_watch((100, 100))

    # AI glides mouse smoothly across 5K2K monitor via injected SendInput moves
    assert logic.process_mouse_event(1200, 600, is_injected=True) is None
    assert logic.process_mouse_event(2500, 1200, is_injected=True) is None

    # Tiny 1-5px physical optical sensor jitter at new position must NOT false-trigger override!
    assert logic.process_mouse_event(2501, 1200, is_injected=False) is None
    assert logic.process_mouse_event(2505, 1204, is_injected=False) is None

    # Genuine >=28px physical movement from the new AI cursor position DOES trigger override
    assert logic.process_mouse_event(2535, 1200, is_injected=False) == "human_override"

    # Physical scroll wheel also yields control immediately
    logic.arm_override_watch((2535, 1200))
    assert logic.process_mouse_event(2535, 1200, is_injected=False, is_wheel=True) == "human_override"


def test_double_escape_window_detection() -> None:
    logic = InputMonitorLogic(mouse_threshold_px=28, double_esc_window_ms=450)

    # Idle: single Esc arms window, second within 450ms aborts
    assert logic.process_key_event(VK_ESCAPE, is_injected=False, now=10.0) is None
    assert logic.process_key_event(VK_ESCAPE, is_injected=False, now=10.35) == "double_escape"

    # Next Esc >450ms later starts a fresh window (does not double-trigger!)
    assert logic.process_key_event(VK_ESCAPE, is_injected=False, now=11.0) is None
    assert logic.process_key_event(VK_ESCAPE, is_injected=False, now=11.6) is None

    # Regular physical typing key while AI acting yields control
    logic.arm_override_watch((500, 500))
    assert logic.process_key_event(0x41, is_injected=False, now=12.0) == "human_override"


def test_own_window_input_ignored_for_override_while_double_esc_still_aborts() -> None:
    logic = InputMonitorLogic(mouse_threshold_px=28, double_esc_window_ms=450)
    logic.arm_override_watch((500, 500))

    # Moving/clicking/scrolling on Local Skydive's own HUD never false-triggers override
    assert logic.process_mouse_event(900, 900, is_injected=False, is_own_window=True) is None
    assert logic.process_mouse_event(900, 900, is_injected=False, is_button_down=True, is_own_window=True) is None
    assert logic.process_mouse_event(900, 900, is_injected=False, is_wheel=True, is_own_window=True) is None

    # Moving slightly (<28px) after exiting the HUD uses the updated anchor (900, 900)
    assert logic.process_mouse_event(910, 905, is_injected=False, is_own_window=False) is None
    # Deliberate move >=28px outside HUD triggers override
    assert logic.process_mouse_event(940, 900, is_injected=False, is_own_window=False) == "human_override"

    # Typing live redirect inside Local Skydive HUD never triggers override
    assert logic.process_key_event(0x41, is_injected=False, now=20.0, is_own_window=True) is None
    # Single Esc inside HUD does NOT trigger override, but Esc x2 STILL triggers emergency abort!
    assert logic.process_key_event(VK_ESCAPE, is_injected=False, now=21.0, is_own_window=True) is None
    assert logic.process_key_event(VK_ESCAPE, is_injected=False, now=21.2, is_own_window=True) == "double_escape"


def test_bare_ctrl_alt_modifiers_allow_invoke_hotkey_while_real_keys_override() -> None:
    logic = InputMonitorLogic(mouse_threshold_px=28, double_esc_window_ms=450, ignore_invoke_modifiers=True)
    logic.arm_override_watch((200, 200))

    # Pressing Ctrl and Alt alone (start of Ctrl+Alt+Space summon chord) does not false-override
    assert logic.process_key_event(VK_LCONTROL, is_injected=False, now=30.0) is None
    assert logic.process_key_event(VK_LMENU, is_injected=False, now=30.05) is None
    # Pressing an actual shortcut key like 'C' (Ctrl+C) in another app immediately overrides
    assert logic.process_key_event(0x43, is_injected=False, now=30.10) == "human_override"
