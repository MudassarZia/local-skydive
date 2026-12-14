"""Unit tests for physical human-override & double-Escape state machine."""

from __future__ import annotations

from local_skydive.safety.input_monitor import VK_ESCAPE, InputMonitorLogic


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
