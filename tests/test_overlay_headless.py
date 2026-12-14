"""PySide6 Windows overlay, HUD pill, and confirmation card smoke tests."""

from __future__ import annotations

import os
import sys

from PySide6.QtWidgets import QApplication

from local_skydive.agent.orchestrator import ConfirmationRequest
from local_skydive.config import PRESET_THEMES, AppConfig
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
from local_skydive.overlay.canvas import SkydiveOverlayCanvas
from local_skydive.overlay.confirm_dialog import ConfirmationCard
from local_skydive.overlay.hud import SkydiveHudPill
from local_skydive.overlay.win32_window import (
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
