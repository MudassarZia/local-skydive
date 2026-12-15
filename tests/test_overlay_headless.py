"""PySide6 Windows overlay, HUD pill, and confirmation card smoke tests."""

from __future__ import annotations

import os
import sys

from PySide6.QtWidgets import QApplication, QWidget

from local_skydive.agent.orchestrator import ConfirmationRequest
from local_skydive.config import PRESET_THEMES, AppConfig
from local_skydive.control.window_info import (
    get_foreground_window_context,
    restore_foreground_window,
)
from local_skydive.models import (
    ActionSpec,
    ActionType,
    AnnotationKind,
    AnnotationSpec,
    InteractionMode,
    SafetyDecision,
    SafetyVerdict,
    ScreenRegion,
    SessionState,
)
from local_skydive.overlay.app import LocalSkydiveApp
from local_skydive.overlay.canvas import SkydiveOverlayCanvas
from local_skydive.overlay.confirm_dialog import ConfirmationCard
from local_skydive.overlay.hud import SkydiveHudPill
from local_skydive.overlay.win32_window import (
    ScreenMapping,
    exclude_window_from_capture,
    physical_to_logical_point,
)
from local_skydive.vision.coordinates import CoordinateMapper


def test_overlay_canvas_hud_and_confirm_card_render_cleanly() -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "windows")
    app = QApplication.instance() or QApplication(sys.argv)
    desktop = ScreenRegion(left=0, top=0, width=1920, height=1080)
    mapper = CoordinateMapper.full_screen(1920, 1080)
    cfg = AppConfig()

    canvas = SkydiveOverlayCanvas(desktop, cfg.theme)
    hud = SkydiveHudPill(cfg, desktop)
    confirm = ConfirmationCard(desktop, cfg.theme)

    try:
        # Exercise all 6 Skydive annotation kinds
        canvas.add_annotations(
            [
                AnnotationSpec(kind=AnnotationKind.CIRCLE, x=200, y=200, text="Start"),
                AnnotationSpec(kind=AnnotationKind.BOX, x=300, y=300, x2=450, y2=400, text="Search"),
                AnnotationSpec(kind=AnnotationKind.ARROW, x=500, y=500, x2=620, y2=580, text="Click"),
                AnnotationSpec(kind=AnnotationKind.LABEL, x=700, y=200, text="Step 1"),
                AnnotationSpec(kind=AnnotationKind.SPOTLIGHT, x=800, y=600, radius=40, text="Focus"),
                AnnotationSpec(kind=AnnotationKind.RIPPLE, x=500, y=500),
            ],
            mapper,
        )
        canvas.set_active_glow(True)
        canvas.update_ghost_cursor(960, 540)
        canvas.update_ghost_cursor(1020, 560)
        canvas.repaint()

        # Verify every preset theme applies cleanly without stylesheet errors
        for theme in PRESET_THEMES.values():
            canvas.set_theme(theme)
            hud.apply_theme(theme)
            confirm.apply_theme(theme)

        hud.set_state(SessionState.THINKING, "Testing HUD")
        hud.set_metrics_text("350ms TTFT | 115 tok/s")
        hud.set_audio_level(0.65)
        hud.append_log("Smoke test log line")

        # Verify mode synchronization & bottom-anchored Settings drawer expansion
        hud.set_mode(InteractionMode.GUIDE)
        assert hud._mode_combo.currentData() == InteractionMode.GUIDE.value
        hud._toggle_drawer(True)
        assert hud.y() + hud.height() <= desktop.bottom

        # Verify 150% DPI physical-to-logical coordinate mapping
        phys = ScreenRegion(left=0, top=0, width=5120, height=2160)
        logi = ScreenRegion(left=0, top=0, width=3413, height=1440)
        lx, ly = physical_to_logical_point(2560, 1080, phys, logi)
        assert abs(lx - 1706.5) < 0.5
        assert abs(ly - 720.0) < 0.5

        confirm.show_request(
            ConfirmationRequest(
                action=ActionSpec(type=ActionType.CLICK, x=500, y=500, target_description="Send"),
                decision=SafetyDecision(
                    verdict=SafetyVerdict.CONFIRM,
                    reason="Sending message",
                    requires_summary="Send message in Discord?",
                ),
                screen_x=960,
                screen_y=540,
            )
        )
        # Verify WDA_EXCLUDEFROMCAPTURE succeeds on the live Win32 HWND
        assert exclude_window_from_capture(int(confirm.winId())) is True
        app.processEvents()
    finally:
        confirm.close()
        hud.close()
        canvas.close()
        app.processEvents()


def test_mixed_dpi_multi_monitor_physical_to_logical_mapping() -> None:
    # Monitor 1: 4K @ 150% DPI (3840x2160 -> 2560x1440)
    # Monitor 2: 1080p @ 100% DPI right of Monitor 1 (1920x1080 -> 1920x1080)
    m1 = ScreenMapping(
        physical=ScreenRegion(left=0, top=0, width=3840, height=2160),
        logical=ScreenRegion(left=0, top=0, width=2560, height=1440),
        dpr=1.5,
    )
    m2_packed = ScreenMapping(
        physical=ScreenRegion(left=3840, top=0, width=1920, height=1080),
        logical=ScreenRegion(left=2560, top=0, width=1920, height=1080),
        dpr=1.0,
    )
    phys_all = ScreenRegion(left=0, top=0, width=5760, height=2160)
    logi_all = ScreenRegion(left=0, top=0, width=4480, height=1440)

    # Center of Monitor 1 (150%): (1920, 1080) -> (1280, 720)
    lx1, ly1 = physical_to_logical_point(1920, 1080, phys_all, logi_all, screens=[m1, m2_packed])
    assert abs(lx1 - 1280.0) < 0.01
    assert abs(ly1 - 720.0) < 0.01

    # Center of Monitor 2 (100%): (3840 + 960, 540) -> (2560 + 960, 540) = (3520, 540)
    # (Uniform virtual-desktop scaling would wrongly produce ~3733.3!)
    lx2, ly2 = physical_to_logical_point(4800, 540, phys_all, logi_all, screens=[m1, m2_packed])
    assert abs(lx2 - 3520.0) < 0.01
    assert abs(ly2 - 540.0) < 0.01

    # Negative-origin left monitor @ 100% beside primary 4K @ 150%
    m_left = ScreenMapping(
        physical=ScreenRegion(left=-1920, top=0, width=1920, height=1080),
        logical=ScreenRegion(left=-1920, top=0, width=1920, height=1080),
        dpr=1.0,
    )
    lx_neg, ly_neg = physical_to_logical_point(-960, 540, phys_all, logi_all, screens=[m_left, m1])
    assert abs(lx_neg - (-960.0)) < 0.01
    assert abs(ly_neg - 540.0) < 0.01


def test_high_contrast_light_theme_readability_and_resume_button() -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "windows")
    app = QApplication.instance() or QApplication(sys.argv)
    desktop = ScreenRegion(left=0, top=0, width=1920, height=1080)
    light = PRESET_THEMES["High Contrast Light"]
    cfg = AppConfig(theme=light)

    hud = SkydiveHudPill(cfg, desktop)
    confirm = ConfirmationCard(desktop, light)
    try:
        hud_qss = hud.styleSheet()
        confirm_qss = confirm.styleSheet()
        # No hardcoded light-on-light dark-mode colors in High Contrast Light theme!
        assert "#CBD5E1" not in hud_qss
        assert "rgba(255, 255, 255, 0.06)" not in hud_qss
        assert "color: #94A3B8" not in hud_qss
        assert "color: #94A3B8" not in confirm_qss
        assert "#0F172A" in hud_qss
        assert "#334155" in hud_qss
        assert "#334155" in confirm_qss

        # Resume button appears ONLY in PAUSED_USER_OVERRIDE and emits resume_clicked
        assert hud._resume_btn.isHidden() is True
        hud.set_state(SessionState.PAUSED_USER_OVERRIDE, "Paused — user has control")
        assert hud._resume_btn.isHidden() is False
        resumed = []
        hud.resume_clicked.connect(lambda: resumed.append(True))
        hud._resume_btn.click()
        assert resumed == [True]
        hud.set_state(SessionState.IDLE, "Ready")
        assert hud._resume_btn.isHidden() is True
        app.processEvents()
    finally:
        confirm.close()
        hud.close()
        app.processEvents()


def test_mic_toggle_reverts_when_voice_listener_fails_to_start(monkeypatch) -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "windows")
    cfg = AppConfig()
    cfg.voice.enabled = False
    cfg.voice.tts_enabled = False
    skydive_app = LocalSkydiveApp(cfg, launch_server=False, persist_prefs=False)
    try:
        monkeypatch.setattr(skydive_app.voice_listener, "start", lambda: False)
        skydive_app.hud._mic_btn.setChecked(True)
        assert skydive_app.hud._mic_btn.isChecked() is False
        assert skydive_app.hud._mic_btn.text() == "Mic OFF"
        assert skydive_app.config.voice.enabled is False

        # Clicking HUD Clear Overlay clears both overlay annotations AND orchestrator session memory
        skydive_app.orchestrator._session_memory.append("Goal: 'Prior request'")
        assert len(skydive_app.orchestrator.session_memory) == 1
        skydive_app.hud.clear_overlay_clicked.emit()
        assert skydive_app.orchestrator.session_memory == []
    finally:
        skydive_app.confirm_card.close()
        skydive_app.hud.close()
        skydive_app.canvas.close()
        skydive_app.qt_app.processEvents()


def test_restore_foreground_window_recovers_focus_after_confirmation_card() -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "windows")
    app = QApplication.instance() or QApplication(sys.argv)
    desktop = ScreenRegion(left=0, top=0, width=1920, height=1080)
    target = QWidget()
    target.setWindowTitle("Target App Window")
    target.resize(300, 200)
    confirm = ConfirmationCard(desktop, PRESET_THEMES["Midnight Cyan"])
    try:
        target.show()
        target.activateWindow()
        app.processEvents()
        target_hwnd = int(target.winId())

        # ConfirmationCard steals foreground activation via activateWindow()
        confirm.show_request(
            ConfirmationRequest(
                action=ActionSpec(type=ActionType.TYPE_TEXT, text="hi", press_enter=True),
                decision=SafetyDecision(verdict=SafetyVerdict.CONFIRM, reason="Send message"),
                screen_x=500,
                screen_y=500,
            )
        )
        app.processEvents()
        confirm.hide()
        app.processEvents()

        # Restoring target_hwnd returns Windows foreground focus back to target!
        assert restore_foreground_window(target_hwnd, timeout_s=0.35) is True
        fg = get_foreground_window_context(include_uia=False)
        assert fg.hwnd == target_hwnd
    finally:
        confirm.close()
        target.close()
        app.processEvents()


def test_mixed_dpi_confirm_card_and_hud_stay_within_monitor_bounds_and_voice_confirm_hides_before_act() -> None:
    import json
    import threading
    import time

    from PySide6.QtCore import QTimer

    from local_skydive.backend.vlm_client import InferenceMetrics, VLMResult

    class _OneShotVLM:
        def __init__(self, content: str) -> None:
            self._content = content

        def complete_streaming(self, _messages, *, cancel_event=None, **kwargs):
            return VLMResult(
                content=self._content,
                reasoning="",
                metrics=InferenceMetrics(10.0, 20.0, 10, 100.0),
                cancelled=False,
            )

    os.environ.setdefault("QT_QPA_PLATFORM", "windows")
    app = QApplication.instance() or QApplication(sys.argv)

    # Monitor 1: 4K @ 150% -> logical 2560x1440; Monitor 2: 1080p @ 100% -> logical 1920x1080 (shorter!)
    m1 = ScreenMapping(
        physical=ScreenRegion(left=0, top=0, width=3840, height=2160),
        logical=ScreenRegion(left=0, top=0, width=2560, height=1440),
        dpr=1.5,
    )
    m2 = ScreenMapping(
        physical=ScreenRegion(left=3840, top=0, width=1920, height=1080),
        logical=ScreenRegion(left=2560, top=0, width=1920, height=1080),
        dpr=1.0,
    )
    phys_all = ScreenRegion(left=0, top=0, width=5760, height=2160)
    logi_all = ScreenRegion(left=0, top=0, width=4480, height=1440)

    confirm = ConfirmationCard(
        phys_all,
        PRESET_THEMES["High Contrast Light"],
        logical_desktop=logi_all,
        screen_mappings=[m1, m2],
    )
    hud = SkydiveHudPill(
        AppConfig(theme=PRESET_THEMES["High Contrast Light"]),
        phys_all,
        logical_desktop=logi_all,
        screen_mappings=[m1, m2],
    )
    try:
        # Near bottom of shorter Monitor 2 (y=1020): card must clamp inside Monitor 2 (<= 1080), NOT dead zone!
        confirm.show_request(
            ConfirmationRequest(
                action=ActionSpec(type=ActionType.CLICK, x=900, y=950, target_description="Send"),
                decision=SafetyDecision(verdict=SafetyVerdict.CONFIRM, reason="Send message"),
                screen_x=4800,
                screen_y=1020,
            )
        )
        app.processEvents()
        assert confirm.x() >= m2.logical.left
        assert confirm.x() + confirm.width() <= m2.logical.right
        assert confirm.y() >= m2.logical.top
        assert confirm.y() + confirm.height() <= m2.logical.bottom

        # HUD pill must center cleanly inside primary Monitor 1 (not straddling bezel at x=2560)
        assert hud.x() >= m1.logical.left
        assert hud.x() + hud.width() <= m1.logical.right
        assert hud.y() + hud.height() <= m1.logical.bottom
    finally:
        confirm.close()
        hud.close()
        app.processEvents()

    # Voice-approved ConfirmationCard MUST finish hiding on GUI thread BEFORE approved action executes!
    cfg = AppConfig()
    cfg.voice.enabled = False
    cfg.voice.tts_enabled = False
    cfg.control.action_gap_ms = 0
    skydive_app = LocalSkydiveApp(cfg, launch_server=False, persist_prefs=False)
    card_visible_when_acted: list[bool] = []
    try:
        skydive_app.orchestrator._window_provider = lambda **_: type(
            "W",
            (),
            {
                "hwnd": 0,
                "title": "Chrome",
                "process_name": "chrome.exe",
                "pid": 999999,
                "is_elevated": False,
                "rect": (0, 0, 1000, 1000),
                "ui_elements": [],
            },
        )()
        skydive_app.orchestrator.controller.type_text = lambda _t, press_enter=False: (  # type: ignore[method-assign]
            card_visible_when_acted.append(skydive_app.confirm_card.isVisible())
        )
        skydive_app.orchestrator.vlm = _OneShotVLM(  # type: ignore[assignment]
            json.dumps(
                {
                    "actions": [
                        {
                            "type": "type_text",
                            "text": "hello",
                            "risk_hint": "high",
                            "target_description": "Send message",
                        }
                    ],
                    "status": "done",
                }
            )
        )
        skydive_app.orchestrator.start()

        def _approve_voice() -> None:
            for _ in range(50):
                if skydive_app.orchestrator._waiting_confirm and skydive_app.confirm_card.isVisible():
                    skydive_app.orchestrator.submit_user_input("yes", source="voice")
                    return
                time.sleep(0.02)

        threading.Thread(target=_approve_voice, daemon=True).start()
        skydive_app.orchestrator.submit_user_input("Send hello", source="voice")
        QTimer.singleShot(1200, skydive_app.qt_app.quit)
        skydive_app.qt_app.exec()
        assert card_visible_when_acted == [False]
    finally:
        skydive_app.orchestrator.stop()
        skydive_app.confirm_card.close()
        skydive_app.hud.close()
        skydive_app.canvas.close()
        skydive_app.qt_app.processEvents()


def test_canvas_renders_precise_and_general_annotations_with_5k2k_and_dpi_scaling() -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "windows")
    app = QApplication.instance() or QApplication(sys.argv)

    # 1. 5120x2160 at dpr=1.0 -> _ui_scale() scales cleanly to 2.0x
    phys_5k = ScreenRegion(left=0, top=0, width=5120, height=2160)
    mapper_5k = CoordinateMapper.full_screen(5120, 2160)
    canvas_5k = SkydiveOverlayCanvas(phys_5k, PRESET_THEMES["Midnight Cyan"], logical_desktop=phys_5k)
    try:
        assert abs(canvas_5k._ui_scale() - 2.0) < 0.01
        canvas_5k.add_annotations(
            [
                AnnotationSpec(kind=AnnotationKind.CIRCLE, x=487, y=989, radius=37, text="Start", precise=True),
                AnnotationSpec(kind=AnnotationKind.CIRCLE, x=300, y=300, radius=28, text="General Area", precise=False),
                AnnotationSpec(kind=AnnotationKind.BOX, x=200, y=200, x2=350, y2=260, text="Exact Box", precise=True),
                AnnotationSpec(kind=AnnotationKind.BOX, x=600, y=200, x2=620, y2=210, text="Soft Region", precise=False),
                AnnotationSpec(kind=AnnotationKind.ARROW, x=700, y=400, x2=820, y2=520, text="Look here", precise=False),
            ],
            mapper_5k,
        )
        canvas_5k.repaint()
        app.processEvents()
        assert canvas_5k._annotations[0].precise is True
        assert canvas_5k._annotations[1].precise is False
    finally:
        canvas_5k.close()
        app.processEvents()

    # 2. 4K at 150% DPI: precise radius computed in physical px converts cleanly into logical px
    phys_4k = ScreenRegion(left=0, top=0, width=3840, height=2160)
    logi_4k = ScreenRegion(left=0, top=0, width=2560, height=1440)
    mapper_4k = CoordinateMapper.full_screen(3840, 2160)
    canvas_4k = SkydiveOverlayCanvas(
        phys_4k,
        PRESET_THEMES["Midnight Cyan"],
        logical_desktop=logi_4k,
        screen_mappings=[ScreenMapping(physical=phys_4k, logical=logi_4k, dpr=1.5)],
    )
    try:
        canvas_4k.add_annotations(
            [AnnotationSpec(kind=AnnotationKind.CIRCLE, x=500, y=500, radius=60, text="Button", precise=True)],
            mapper_4k,
        )
        assert abs(canvas_4k._annotations[0].radius - 40.0) < 1.0
    finally:
        canvas_4k.close()
        app.processEvents()

    # 3. Mixed-DPI monitor seam: precise circle near right border of 150% Monitor 1 must keep
    # Monitor 1's 1.5x scale (60px -> 40 logical px), never bleeding onto 100% Monitor 2!
    m1 = ScreenMapping(
        physical=ScreenRegion(left=0, top=0, width=3840, height=2160),
        logical=ScreenRegion(left=0, top=0, width=2560, height=1440),
        dpr=1.5,
    )
    m2 = ScreenMapping(
        physical=ScreenRegion(left=3840, top=0, width=1920, height=1080),
        logical=ScreenRegion(left=2560, top=0, width=1920, height=1080),
        dpr=1.0,
    )
    phys_dual = ScreenRegion(left=0, top=0, width=5760, height=2160)
    logi_dual = ScreenRegion(left=0, top=0, width=4480, height=1440)
    mapper_dual = CoordinateMapper.full_screen(5760, 2160)
    canvas_dual = SkydiveOverlayCanvas(
        phys_dual,
        PRESET_THEMES["Midnight Cyan"],
        logical_desktop=logi_dual,
        screen_mappings=[m1, m2],
    )
    try:
        nx, ny = mapper_dual.screen_to_norm(3815, 500)  # 25px inside Monitor 1's right seam
        canvas_dual.add_annotations(
            [
                AnnotationSpec(kind=AnnotationKind.CIRCLE, x=nx, y=ny, radius=60, text="Edge Button", precise=True),
                AnnotationSpec(kind=AnnotationKind.SPOTLIGHT, x=nx, y=ny, radius=60, text="Focus", precise=True),
                AnnotationSpec(kind=AnnotationKind.BOX, x=100, y=5, x2=220, y2=25, text="Top Tab", precise=True),
                AnnotationSpec(kind=AnnotationKind.BOX, x=980, y=990, x2=999, y2=999, text="Corner", precise=False),
            ],
            mapper_dual,
        )
        assert abs(canvas_dual._annotations[0].radius - 40.0) < 0.5
        assert abs(canvas_dual._annotations[1].radius - 40.0) < 0.5
        canvas_dual.repaint()
        app.processEvents()
    finally:
        canvas_dual.close()
        app.processEvents()


def test_screen_text_overlay_replaces_talking_and_speed_mode_switches_cleanly(monkeypatch) -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "windows")
    cfg = AppConfig()
    cfg.voice.enabled = False
    skydive_app = LocalSkydiveApp(cfg, launch_server=False, persist_prefs=False)
    spoken_audio: list[str] = []
    monkeypatch.setattr(skydive_app.speaker, "speak", lambda txt, **kw: spoken_audio.append(txt))

    try:
        # Default TTS must be OFF and _on_speech must write text on screen WITHOUT speaking aloud!
        assert cfg.voice.tts_enabled is False
        skydive_app._on_speech("Yes, I can hear you!")
        skydive_app.qt_app.processEvents()
        assert spoken_audio == []
        assert any(
            a.kind == AnnotationKind.TEXT and a.text == "Yes, I can hear you!"
            for a in skydive_app.canvas._annotations
        )

        # Updating screen text replaces prior ephemeral message cleanly without stacking
        skydive_app._on_speech("Updated answer")
        skydive_app.qt_app.processEvents()
        msg_anns = [a for a in skydive_app.canvas._annotations if a.is_screen_message]
        assert len(msg_anns) == 1
        assert msg_anns[0].text == "Updated answer"

        # Explicit TEXT with red + big font + replace + persistent + LINE + FREEHAND render cleanly
        mapper = CoordinateMapper.full_screen(
            skydive_app.screen.virtual_desktop.width,
            skydive_app.screen.virtual_desktop.height,
        )
        skydive_app.canvas.add_annotations(
            [
                AnnotationSpec(
                    kind=AnnotationKind.TEXT,
                    x=500,
                    y=400,
                    text="YES!",
                    color="red",
                    font_size=120,
                    persistent=True,
                    replace=True,
                ),
                AnnotationSpec(kind=AnnotationKind.LINE, x=100, y=200, x2=300, y2=200, color="yellow"),
                AnnotationSpec(
                    kind=AnnotationKind.FREEHAND,
                    points=[(200, 300), (240, 340), (320, 260)],
                    color="lime",
                ),
            ],
            mapper,
        )
        assert len(skydive_app.canvas._annotations) == 3
        assert skydive_app.canvas._annotations[0].persistent is True
        assert skydive_app.canvas._annotations[0].font_size == 120
        skydive_app.canvas.repaint()
        skydive_app.qt_app.processEvents()

        # HUD Speed Mode selector toggles between default and fastest cleanly
        idx_fast = skydive_app.hud._speed_mode_combo.findData("fastest")
        assert idx_fast >= 0
        skydive_app.hud._speed_mode_combo.setCurrentIndex(idx_fast)
        assert skydive_app.config.control.speed_mode == "fastest"
    finally:
        skydive_app.confirm_card.close()
        skydive_app.hud.close()
        skydive_app.canvas.close()
        skydive_app.qt_app.processEvents()


def test_hud_non_activating_show_typing_guard_and_live_win32_passthrough() -> None:
    import ctypes
    import threading
    from ctypes import wintypes

    from PySide6.QtCore import QTimer

    from local_skydive.control.window_info import (
        find_top_external_window,
        get_window_context_at_point,
    )
    from local_skydive.overlay.win32_window import set_window_click_through

    os.environ.setdefault("QT_QPA_PLATFORM", "windows")
    app = QApplication.instance() or QApplication(sys.argv)

    bg = QWidget()
    bg.setWindowTitle("Underlying Test Window")
    bg.setGeometry(150, 150, 700, 450)

    cfg = AppConfig()
    cfg.voice.enabled = False
    cfg.voice.tts_enabled = False
    skydive_app = LocalSkydiveApp(cfg, launch_server=False, persist_prefs=False)
    hud = skydive_app.hud
    try:
        # 1. HUD sets proper title and WA_ShowWithoutActivating so showing it does NOT steal focus!
        assert hud.windowTitle() == "Local Skydive"
        bg.show()
        bg.activateWindow()
        app.processEvents()
        bg_hwnd = int(bg.winId())
        assert restore_foreground_window(bg_hwnd, timeout_s=0.35) is True

        hud.move(220, 220)
        hud.show()
        app.processEvents()
        hud_hwnd = int(hud.winId())
        fg_after_show = get_foreground_window_context(include_uia=False)
        assert fg_after_show.hwnd == bg_hwnd

        # 2. Live Win32 set_window_click_through toggles WindowFromPoint cleanly on the real HUD HWND
        rect = wintypes.RECT()
        ctypes.windll.user32.GetWindowRect(hud_hwnd, ctypes.byref(rect))
        cx = (int(rect.left) + int(rect.right)) // 2
        cy = (int(rect.top) + int(rect.bottom)) // 2

        win_solid = get_window_context_at_point(cx, cy)
        assert win_solid.hwnd == hud_hwnd

        assert set_window_click_through(hud_hwnd, True) is True
        app.processEvents()
        win_through = get_window_context_at_point(cx, cy)
        assert win_through.hwnd != hud_hwnd

        assert set_window_click_through(hud_hwnd, False) is True
        app.processEvents()
        win_restored = get_window_context_at_point(cx, cy)
        assert win_restored.hwnd == hud_hwnd

        # 3. Cross-thread _set_hud_passthrough round-trips cleanly onto GUI thread without deadlock
        #    and preserves WDA_EXCLUDEFROMCAPTURE while immediately restoring HUD hit-testing!
        from PySide6.QtCore import QEventLoop

        loop = QEventLoop()
        worker_results: list[tuple[bool, bool, bool, bool]] = []

        def _worker() -> None:
            ok_on = skydive_app._set_hud_passthrough(True)
            through_hwnd = get_window_context_at_point(cx, cy).hwnd
            ok_off = skydive_app._set_hud_passthrough(False)
            restored_hwnd = get_window_context_at_point(cx, cy).hwnd
            worker_results.append((ok_on, through_hwnd != hud_hwnd, ok_off, restored_hwnd == hud_hwnd))
            QTimer.singleShot(0, loop.quit)

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        QTimer.singleShot(1000, loop.quit)
        loop.exec()
        t.join(timeout=1.0)
        assert worker_results == [(True, True, True, True)]
        assert get_window_context_at_point(cx, cy).hwnd == hud_hwnd

        # Verify WDA_EXCLUDEFROMCAPTURE display affinity stayed intact after click-through toggling
        affinity = wintypes.DWORD(0)
        ctypes.windll.user32.GetWindowDisplayAffinity.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        ctypes.windll.user32.GetWindowDisplayAffinity.restype = wintypes.BOOL
        assert ctypes.windll.user32.GetWindowDisplayAffinity(hud_hwnd, ctypes.byref(affinity))
        assert int(affinity.value) == 0x00000011

        # 4. Typing guard protects active text entry and resets cleanly on submit
        assert hud.is_user_typing_input() is False
        hud._input.setText("Open Chrome")
        assert hud.is_user_typing_input() is True
        submitted: list[str] = []
        hud.command_submitted.connect(submitted.append)
        hud._submit_text()
        assert submitted == ["Open Chrome"]
        assert hud.is_user_typing_input() is False

        # 5. Activating HUD and clicking Submit / Yield returns focus off own PID onto an external window
        ext_hwnd = find_top_external_window(exclude_pid=os.getpid())
        assert ext_hwnd >= 0
        if ext_hwnd > 0:
            pid = wintypes.DWORD(0)
            ctypes.windll.user32.GetWindowThreadProcessId(ext_hwnd, ctypes.byref(pid))
            assert int(pid.value) != os.getpid()

            # Focus HUD explicitly, then yield focus back to external window
            assert restore_foreground_window(hud_hwnd, timeout_s=0.35) is True
            assert get_foreground_window_context(include_uia=False).pid == os.getpid()
            assert hud.yield_focus_to_previous_window() is True
            assert get_foreground_window_context(include_uia=False).pid != os.getpid()
    finally:
        skydive_app.confirm_card.close()
        skydive_app.hud.close()
        skydive_app.canvas.close()
        bg.close()
        app.processEvents()




