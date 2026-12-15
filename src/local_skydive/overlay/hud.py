"""Floating minimal Skydive command HUD pill (voice+text bar, mode/model/speed/theme, STOP)."""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from local_skydive.config import PRESET_THEMES, AppConfig, ThemeConfig
from local_skydive.control.window_info import restore_foreground_window
from local_skydive.models import InteractionMode, ScreenRegion, SessionState
from local_skydive.overlay.win32_window import ScreenMapping, exclude_window_from_capture


class SkydiveHudPill(QWidget):
    """Draggable, always-on-top, capture-excluded command dock matching OpenAI Skydive UX."""

    command_submitted = Signal(str)
    resume_clicked = Signal()
    stop_clicked = Signal()
    mic_toggled = Signal(bool)
    mode_changed = Signal(str)
    speed_mode_changed = Signal(str)
    profile_changed = Signal(str)
    pointer_speed_changed = Signal(float)
    theme_changed = Signal(str)
    safety_option_changed = Signal(str, bool)
    custom_instructions_changed = Signal(str)
    clear_overlay_clicked = Signal()
    open_logs_clicked = Signal()
    quit_clicked = Signal()

    def __init__(
        self,
        config: AppConfig,
        desktop: ScreenRegion,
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
        self._config = config
        self._desktop = desktop
        self._logical_desktop = logical_desktop or desktop
        self._screen_mappings = list(screen_mappings) if screen_mappings else []
        self._anchor_desktop = self._pick_primary_logical_screen()
        self._drag_pos: QPoint | None = None
        self._excluded = False
        self._mic_active = config.voice.enabled

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        self._shell = QWidget(self)
        self._shell.setObjectName("hudShell")
        shell_layout = QVBoxLayout(self._shell)
        shell_layout.setContentsMargins(14, 10, 14, 10)
        shell_layout.setSpacing(8)

        # --- Top Status Strip ---
        top_row = QHBoxLayout()
        top_row.setSpacing(10)

        self._status_dot = QLabel("●")
        self._status_dot.setObjectName("statusDot")
        top_row.addWidget(self._status_dot)

        self._status_label = QLabel("Local Skydive • Ready (Esc×2 to abort)")
        self._status_label.setObjectName("statusLabel")
        top_row.addWidget(self._status_label, 1)

        self._metrics_label = QLabel("")
        self._metrics_label.setObjectName("metricsLabel")
        top_row.addWidget(self._metrics_label)

        self._settings_btn = QPushButton("Settings")
        self._settings_btn.setObjectName("ghostBtn")
        self._settings_btn.setCheckable(True)
        self._settings_btn.toggled.connect(self._toggle_drawer)
        top_row.addWidget(self._settings_btn)

        self._quit_btn = QPushButton("✕")
        self._quit_btn.setObjectName("ghostBtn")
        self._quit_btn.setFixedWidth(28)
        self._quit_btn.setToolTip("Exit Local Skydive")
        self._quit_btn.clicked.connect(self.quit_clicked.emit)
        top_row.addWidget(self._quit_btn)

        shell_layout.addLayout(top_row)

        # --- Primary Command Row (Mic + Text Input + Mode + Model + STOP) ---
        cmd_row = QHBoxLayout()
        cmd_row.setSpacing(8)

        self._mic_btn = QPushButton("Mic ON" if self._mic_active else "Mic OFF")
        self._mic_btn.setObjectName("micBtn")
        self._mic_btn.setCheckable(True)
        self._mic_btn.setChecked(self._mic_active)
        self._mic_btn.toggled.connect(self._handle_mic_toggle)
        cmd_row.addWidget(self._mic_btn)

        self._level_bar = QProgressBar()
        self._level_bar.setRange(0, 100)
        self._level_bar.setValue(0)
        self._level_bar.setTextVisible(False)
        self._level_bar.setFixedSize(46, 10)
        self._level_bar.setObjectName("levelBar")
        cmd_row.addWidget(self._level_bar)

        self._input = QLineEdit()
        self._input.setObjectName("commandInput")
        self._input.setPlaceholderText("Speak or type any desktop task... (type while acting to redirect)")
        self._input.setMinimumWidth(420)
        self._input.returnPressed.connect(self._submit_text)
        cmd_row.addWidget(self._input, 1)

        self._send_btn = QPushButton("Go")
        self._send_btn.setObjectName("accentBtn")
        self._send_btn.clicked.connect(self._submit_text)
        cmd_row.addWidget(self._send_btn)

        self._mode_combo = QComboBox()
        self._mode_combo.setObjectName("pillCombo")
        self._mode_combo.addItem("Act", InteractionMode.ACT.value)
        self._mode_combo.addItem("Guide Only", InteractionMode.GUIDE.value)
        m_idx = self._mode_combo.findData(config.initial_mode)
        if m_idx >= 0:
            self._mode_combo.setCurrentIndex(m_idx)
        self._mode_combo.currentIndexChanged.connect(
            lambda _: self.mode_changed.emit(str(self._mode_combo.currentData()))
        )
        cmd_row.addWidget(self._mode_combo)

        self._speed_mode_combo = QComboBox()
        self._speed_mode_combo.setObjectName("pillCombo")
        self._speed_mode_combo.setToolTip("Speed mode: Default (smooth) vs Fastest (Skydive turbo speed)")
        self._speed_mode_combo.addItem("Default", "default")
        self._speed_mode_combo.addItem("Fastest", "fastest")
        sm_idx = self._speed_mode_combo.findData(config.control.speed_mode)
        if sm_idx >= 0:
            self._speed_mode_combo.setCurrentIndex(sm_idx)
        self._speed_mode_combo.currentIndexChanged.connect(
            lambda _: self.speed_mode_changed.emit(str(self._speed_mode_combo.currentData()))
        )
        cmd_row.addWidget(self._speed_mode_combo)

        self._profile_combo = QComboBox()
        self._profile_combo.setObjectName("pillCombo")
        for pid, prof in config.profiles.items():
            self._profile_combo.addItem(prof.display_name, pid)
        idx = self._profile_combo.findData(config.active_profile)
        if idx >= 0:
            self._profile_combo.setCurrentIndex(idx)
        self._profile_combo.currentIndexChanged.connect(
            lambda _: self.profile_changed.emit(str(self._profile_combo.currentData()))
        )
        cmd_row.addWidget(self._profile_combo)

        self._resume_btn = QPushButton("Resume")
        self._resume_btn.setObjectName("resumeBtn")
        self._resume_btn.setToolTip("Resume paused task (or say/type 'resume')")
        self._resume_btn.setVisible(False)
        self._resume_btn.clicked.connect(self.resume_clicked.emit)
        cmd_row.addWidget(self._resume_btn)

        self._stop_btn = QPushButton("STOP")
        self._stop_btn.setObjectName("stopBtn")
        self._stop_btn.clicked.connect(self.stop_clicked.emit)
        cmd_row.addWidget(self._stop_btn)

        shell_layout.addLayout(cmd_row)

        # --- Collapsible Settings & Activity Drawer (Skydive customization) ---
        self._drawer = QWidget()
        self._drawer.setVisible(False)
        drawer_layout = QVBoxLayout(self._drawer)
        drawer_layout.setContentsMargins(0, 6, 0, 0)
        drawer_layout.setSpacing(8)

        opts_row = QHBoxLayout()
        opts_row.setSpacing(14)

        opts_row.addWidget(QLabel("Pointer Speed:"))
        self._speed_slider = QSlider(Qt.Orientation.Horizontal)
        self._speed_slider.setRange(5, 30)  # 0.5x to 3.0x
        self._speed_slider.setValue(int(round(config.control.pointer_speed * 10)))
        self._speed_slider.setFixedWidth(110)
        self._speed_val_label = QLabel(f"{config.control.pointer_speed:.1f}x")
        self._speed_slider.valueChanged.connect(self._on_speed_changed)
        opts_row.addWidget(self._speed_slider)
        opts_row.addWidget(self._speed_val_label)

        opts_row.addWidget(QLabel("Theme:"))
        self._theme_combo = QComboBox()
        self._theme_combo.setObjectName("pillCombo")
        for tname in PRESET_THEMES:
            self._theme_combo.addItem(tname, tname)
        t_idx = self._theme_combo.findData(config.theme.name)
        if t_idx >= 0:
            self._theme_combo.setCurrentIndex(t_idx)
        self._theme_combo.currentIndexChanged.connect(
            lambda _: self.theme_changed.emit(str(self._theme_combo.currentData()))
        )
        opts_row.addWidget(self._theme_combo)

        self._chk_confirm = QCheckBox("Confirm High-Stakes")
        self._chk_confirm.setChecked(config.safety.confirm_high_stakes)
        self._chk_confirm.toggled.connect(lambda v: self.safety_option_changed.emit("confirm_high_stakes", v))
        opts_row.addWidget(self._chk_confirm)

        self._chk_terminals = QCheckBox("Block Terminals")
        self._chk_terminals.setChecked(config.safety.block_terminals)
        self._chk_terminals.setToolTip(
            "Prevent typing or clicking inside terminal windows (Win key and opening normal apps still work)"
        )
        self._chk_terminals.toggled.connect(lambda v: self.safety_option_changed.emit("block_terminals", v))
        opts_row.addWidget(self._chk_terminals)

        clear_btn = QPushButton("Clear Overlay")
        clear_btn.setObjectName("ghostBtn")
        clear_btn.setToolTip("Clear screen annotations and short-term session memory")
        clear_btn.clicked.connect(self.clear_overlay_clicked.emit)
        opts_row.addWidget(clear_btn)

        logs_btn = QPushButton("Open Logs")
        logs_btn.setObjectName("ghostBtn")
        logs_btn.setToolTip("Open folder containing the past 10 debugging session logs")
        logs_btn.clicked.connect(self.open_logs_clicked.emit)
        opts_row.addWidget(logs_btn)
        opts_row.addStretch(1)

        drawer_layout.addLayout(opts_row)

        ci_row = QHBoxLayout()
        ci_row.setSpacing(8)
        ci_row.addWidget(QLabel("Custom Instructions:"))
        self._custom_instr_input = QLineEdit()
        self._custom_instr_input.setObjectName("commandInput")
        self._custom_instr_input.setPlaceholderText(
            "Optional rules Skydive always follows (e.g. 'Prefer Chrome; never close VS Code') • Ctrl+Alt+Space summons HUD"
        )
        self._custom_instr_input.setText(config.custom_instructions)
        self._custom_instr_input.editingFinished.connect(
            lambda: self.custom_instructions_changed.emit(self._custom_instr_input.text().strip())
        )
        ci_row.addWidget(self._custom_instr_input, 1)
        drawer_layout.addLayout(ci_row)

        self._log_view = QPlainTextEdit()
        self._log_view.setReadOnly(True)
        self._log_view.setMaximumBlockCount(120)
        self._log_view.setFixedHeight(110)
        self._log_view.setObjectName("logView")
        drawer_layout.addWidget(self._log_view)

        shell_layout.addWidget(self._drawer)
        outer.addWidget(self._shell)

        self.apply_theme(config.theme)
        self.adjustSize()
        self._reposition_bottom_center()

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        if not self._excluded:
            exclude_window_from_capture(int(self.winId()))
            self._excluded = True

    def _pick_primary_logical_screen(self) -> ScreenRegion:
        """Choose the primary monitor's logical rect so the HUD never straddles bezels or dead zones."""
        if not self._screen_mappings:
            return self._logical_desktop
        for m in self._screen_mappings:
            if m.physical.left <= 0 < m.physical.right and m.physical.top <= 0 < m.physical.bottom:
                return m.logical
        return self._screen_mappings[0].logical

    def _screen_bounds_for_current_pos(self) -> ScreenRegion:
        if not self._screen_mappings:
            return self._logical_desktop
        cx = self.x() + self.width() // 2
        cy = self.y() + self.height() // 2
        for m in self._screen_mappings:
            if m.logical.left <= cx < m.logical.right and m.logical.top <= cy < m.logical.bottom:
                return m.logical
        return self._anchor_desktop

    def _reposition_bottom_center(self) -> None:
        self.adjustSize()
        bounds = self._anchor_desktop
        x = bounds.left + (bounds.width - self.width()) // 2
        y = bounds.bottom - self.height() - 62
        self.move(
            max(bounds.left + 12, x),
            max(bounds.top + 12, y),
        )

    def set_mode(self, mode: InteractionMode) -> None:
        idx = self._mode_combo.findData(mode.value)
        if idx >= 0 and self._mode_combo.currentIndex() != idx:
            self._mode_combo.blockSignals(True)
            self._mode_combo.setCurrentIndex(idx)
            self._mode_combo.blockSignals(False)

    def set_speed_mode(self, speed_mode: str) -> None:
        idx = self._speed_mode_combo.findData(speed_mode)
        if idx >= 0 and self._speed_mode_combo.currentIndex() != idx:
            self._speed_mode_combo.blockSignals(True)
            self._speed_mode_combo.setCurrentIndex(idx)
            self._speed_mode_combo.blockSignals(False)

    def set_profile(self, profile_id: str) -> None:
        idx = self._profile_combo.findData(profile_id)
        if idx >= 0 and self._profile_combo.currentIndex() != idx:
            self._profile_combo.blockSignals(True)
            self._profile_combo.setCurrentIndex(idx)
            self._profile_combo.blockSignals(False)

    def set_mic_active(self, active: bool) -> None:
        """Synchronize the HUD Mic button state without re-emitting mic_toggled."""
        self._mic_active = active
        self._mic_btn.blockSignals(True)
        self._mic_btn.setChecked(active)
        self._mic_btn.setText("Mic ON" if active else "Mic OFF")
        self._mic_btn.blockSignals(False)

    def focus_command_input(self) -> None:
        """Summon HUD to front and focus the command bar (e.g. via global Ctrl+Alt+Space hotkey)."""
        self.show()
        self.raise_()
        self.activateWindow()
        restore_foreground_window(int(self.winId()), timeout_s=0.15)
        self._input.setFocus()
        self._input.selectAll()

    def apply_theme(self, theme: ThemeConfig) -> None:
        self.setStyleSheet(
            f"""
            QWidget#hudShell {{
                background-color: {theme.hud_bg};
                border: 1.5px solid {theme.hud_border};
                border-radius: 16px;
            }}
            QLabel {{
                color: {theme.hud_text};
                font-family: 'Segoe UI';
                font-size: 12px;
            }}
            QLabel#statusDot {{
                color: {theme.success};
                font-size: 14px;
            }}
            QLabel#statusLabel {{
                font-weight: 600;
            }}
            QLabel#metricsLabel {{
                color: {theme.muted_text};
                font-size: 11px;
            }}
            QLineEdit#commandInput {{
                background-color: {theme.input_bg};
                color: {theme.hud_text};
                border: 1px solid {theme.hud_border};
                border-radius: 10px;
                padding: 7px 12px;
                font-size: 13px;
            }}
            QLineEdit#commandInput:focus {{
                border: 1.5px solid {theme.accent};
            }}
            QComboBox#pillCombo {{
                background-color: {theme.input_bg};
                color: {theme.hud_text};
                border: 1px solid {theme.hud_border};
                border-radius: 8px;
                padding: 6px 10px;
                font-size: 12px;
            }}
            QComboBox#pillCombo QAbstractItemView {{
                background-color: {theme.hud_bg};
                color: {theme.hud_text};
                border: 1px solid {theme.hud_border};
                selection-background-color: {theme.accent};
                selection-color: {theme.accent_text};
                outline: 0;
            }}
            QPushButton#accentBtn {{
                background-color: {theme.accent};
                color: {theme.accent_text};
                border: none;
                border-radius: 9px;
                padding: 7px 14px;
                font-weight: 700;
            }}
            QPushButton#resumeBtn {{
                background-color: {theme.success};
                color: {theme.success_text};
                border: none;
                border-radius: 9px;
                padding: 7px 12px;
                font-weight: 700;
            }}
            QPushButton#stopBtn {{
                background-color: {theme.danger};
                color: #FFFFFF;
                border: none;
                border-radius: 9px;
                padding: 7px 14px;
                font-weight: 700;
            }}
            QPushButton#micBtn {{
                background-color: {theme.surface_bg};
                color: {theme.hud_text};
                border: 1px solid {theme.hud_border};
                border-radius: 9px;
                padding: 7px 11px;
                font-weight: 600;
            }}
            QPushButton#micBtn:checked {{
                background-color: {theme.accent};
                color: {theme.accent_text};
                border-color: {theme.accent};
            }}
            QPushButton#ghostBtn {{
                background-color: transparent;
                color: {theme.muted_text};
                border: 1px solid {theme.hud_border};
                border-radius: 7px;
                padding: 4px 8px;
                font-size: 11px;
            }}
            QPushButton#ghostBtn:checked {{
                background-color: {theme.surface_bg};
                color: {theme.hud_text};
                border-color: {theme.accent};
                font-weight: 600;
            }}
            QCheckBox {{
                color: {theme.hud_text};
                font-size: 11px;
            }}
            QProgressBar#levelBar {{
                background-color: {theme.surface_bg};
                border: none;
                border-radius: 5px;
            }}
            QProgressBar#levelBar::chunk {{
                background-color: {theme.accent};
                border-radius: 5px;
            }}
            QPlainTextEdit#logView {{
                background-color: {theme.log_bg};
                color: {theme.log_text};
                border: 1px solid {theme.hud_border};
                border-radius: 8px;
                font-family: 'Cascadia Mono', 'Consolas', monospace;
                font-size: 11px;
            }}
            """
        )

    def set_state(self, state: SessionState, detail: str) -> None:
        dot_colors = {
            SessionState.IDLE: "#22C55E",
            SessionState.STARTING_MODEL: "#F59E0B",
            SessionState.LISTENING: "#38BDF8",
            SessionState.SEEING: "#38BDF8",
            SessionState.THINKING: "#A78BFA",
            SessionState.ACTING: "#F97316",
            SessionState.WAITING_CONFIRMATION: "#F59E0B",
            SessionState.PAUSED_USER_OVERRIDE: "#EAB308",
            SessionState.ERROR: "#EF4444",
        }
        col = dot_colors.get(state, "#38BDF8")
        self._status_dot.setStyleSheet(f"color: {col}; font-size: 14px;")
        self._status_label.setText(f"{state.value.replace('_', ' ').title()} • {detail}" if detail else state.value)
        self._resume_btn.setVisible(state == SessionState.PAUSED_USER_OVERRIDE)

    def set_metrics_text(self, text: str) -> None:
        self._metrics_label.setText(text)

    def set_audio_level(self, level_0_to_1: float) -> None:
        self._level_bar.setValue(int(max(0.0, min(1.0, level_0_to_1)) * 100))

    def append_log(self, msg: str) -> None:
        self._log_view.appendPlainText(msg)

    def _submit_text(self) -> None:
        text = self._input.text().strip()
        if not text:
            return
        self._input.clear()
        self.command_submitted.emit(text)

    def _handle_mic_toggle(self, checked: bool) -> None:
        self._mic_active = checked
        self._mic_btn.setText("Mic ON" if checked else "Mic OFF")
        self.mic_toggled.emit(checked)

    def _on_speed_changed(self, raw_val: int) -> None:
        speed = raw_val / 10.0
        self._speed_val_label.setText(f"{speed:.1f}x")
        self.pointer_speed_changed.emit(speed)

    def _toggle_drawer(self, expanded: bool) -> None:
        # Keep the bottom edge anchored so expanding the Settings drawer never pushes off-screen
        bounds = self._screen_bounds_for_current_pos()
        old_bottom = self.y() + self.height()
        self._drawer.setVisible(expanded)
        self.adjustSize()
        new_y = max(
            bounds.top + 12,
            min(bounds.bottom - self.height() - 12, old_bottom - self.height()),
        )
        new_x = max(
            bounds.left + 12,
            min(bounds.right - self.width() - 12, self.x()),
        )
        self.move(new_x, new_y)

    # Smooth dragging on the HUD pill background
    def mousePressEvent(self, event: QMouseEvent) -> None:  # type: ignore[override]
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # type: ignore[override]
        if self._drag_pos is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)
            event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # type: ignore[override]
        self._drag_pos = None
        super().mouseReleaseEvent(event)
