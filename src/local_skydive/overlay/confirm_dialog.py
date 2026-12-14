"""Near-target non-capture interactive confirmation card for high-stakes Skydive actions."""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from local_skydive.agent.orchestrator import ConfirmationRequest
from local_skydive.config import ThemeConfig
from local_skydive.models import ScreenRegion
from local_skydive.overlay.win32_window import (
    ScreenMapping,
    exclude_window_from_capture,
    physical_to_logical_point,
)


class ConfirmationCard(QWidget):
    """Floating approval popup displayed right near the action target (excluded from capture)."""

    decided = Signal(bool)

    def __init__(
        self,
        desktop: ScreenRegion,
        theme: ThemeConfig,
        logical_desktop: ScreenRegion | None = None,
        screen_mappings: Sequence[ScreenMapping] | None = None,
    ) -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._desktop = desktop
        self._logical_desktop = logical_desktop or desktop
        self._screen_mappings = list(screen_mappings) if screen_mappings is not None else None
        self._theme = theme
        self._excluded = False
        self.setFixedWidth(400)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)

        self._card = QWidget(self)
        self._card.setObjectName("confirmCard")
        layout = QVBoxLayout(self._card)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(8)

        self._title = QLabel("Confirm High-Stakes Action")
        self._title.setObjectName("confirmTitle")
        layout.addWidget(self._title)

        self._summary = QLabel("")
        self._summary.setWordWrap(True)
        self._summary.setObjectName("confirmSummary")
        layout.addWidget(self._summary)

        self._reason = QLabel("")
        self._reason.setWordWrap(True)
        self._reason.setObjectName("confirmReason")
        layout.addWidget(self._reason)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)

        self._deny_btn = QPushButton("Deny (N)")
        self._deny_btn.setObjectName("denyBtn")
        self._deny_btn.clicked.connect(lambda: self._finish(False))

        self._approve_btn = QPushButton("Approve (Y)")
        self._approve_btn.setObjectName("approveBtn")
        self._approve_btn.clicked.connect(lambda: self._finish(True))

        btn_row.addWidget(self._deny_btn)
        btn_row.addWidget(self._approve_btn)
        layout.addLayout(btn_row)

        self._hint = QLabel("Voice: say 'yes' or 'cancel'  •  Double-Esc to abort")
        self._hint.setObjectName("confirmHint")
        layout.addWidget(self._hint)

        root.addWidget(self._card)
        self.apply_theme(theme)

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        if not self._excluded:
            exclude_window_from_capture(int(self.winId()))
            self._excluded = True

    def apply_theme(self, theme: ThemeConfig) -> None:
        self._theme = theme
        self.setStyleSheet(
            f"""
            QWidget#confirmCard {{
                background-color: {theme.hud_bg};
                border: 2px solid {theme.highlight};
                border-radius: 14px;
            }}
            QLabel#confirmTitle {{
                color: {theme.highlight};
                font-family: 'Segoe UI';
                font-size: 13px;
                font-weight: 700;
            }}
            QLabel#confirmSummary {{
                color: {theme.hud_text};
                font-family: 'Segoe UI';
                font-size: 13px;
                font-weight: 600;
            }}
            QLabel#confirmReason {{
                color: {theme.muted_text};
                font-family: 'Segoe UI';
                font-size: 11px;
            }}
            QLabel#confirmHint {{
                color: {theme.hint_text};
                font-family: 'Segoe UI';
                font-size: 10px;
            }}
            QPushButton#approveBtn {{
                background-color: {theme.success};
                color: {theme.success_text};
                border: none;
                border-radius: 8px;
                padding: 8px 14px;
                font-weight: 700;
                font-size: 12px;
            }}
            QPushButton#denyBtn {{
                background-color: {theme.danger};
                color: #FFFFFF;
                border: none;
                border-radius: 8px;
                padding: 8px 14px;
                font-weight: 700;
                font-size: 12px;
            }}
            """
        )

    def show_request(self, req: ConfirmationRequest) -> None:
        self._summary.setText(req.decision.requires_summary or req.action.target_description or req.action.type.value)
        self._reason.setText(req.decision.reason)
        self.adjustSize()

        # Position right near the target in Qt logical coordinates without going off-screen
        w, h = self.width(), self.height()
        lx, ly = physical_to_logical_point(
            req.screen_x,
            req.screen_y,
            self._desktop,
            self._logical_desktop,
            screens=self._screen_mappings,
        )
        px = max(
            self._logical_desktop.left + 20,
            min(self._logical_desktop.right - w - 20, round(lx) - w // 2),
        )
        py = round(ly) + 36
        if py + h > self._logical_desktop.bottom - 90:
            py = max(self._logical_desktop.top + 20, round(ly) - h - 36)
        self.move(int(px), int(py))
        self.show()
        self.raise_()
        self.activateWindow()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # type: ignore[override]
        if event.key() in (Qt.Key.Key_Y, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._finish(True)
            return
        if event.key() in (Qt.Key.Key_N, Qt.Key.Key_Escape):
            self._finish(False)
            return
        super().keyPressEvent(event)

    def _finish(self, approved: bool) -> None:
        self.hide()
        self.decided.emit(approved)
