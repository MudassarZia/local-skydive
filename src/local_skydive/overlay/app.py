"""Unified PySide6 desktop application wiring Skydive overlay, HUD, voice, safety, and local Qwen."""

from __future__ import annotations

import sys
import threading

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QApplication

from local_skydive.agent.orchestrator import (
    OrchestratorCallbacks,
    SkydiveOrchestrator,
)
from local_skydive.backend.server_manager import LocalServerManager, query_gpu_vram_mb
from local_skydive.backend.vlm_client import InferenceMetrics, VLMClient
from local_skydive.config import PRESET_THEMES, AppConfig
from local_skydive.control.win32_input import enable_per_monitor_dpi_awareness
from local_skydive.models import AnnotationSpec, InteractionMode, SessionState
from local_skydive.overlay.canvas import SkydiveOverlayCanvas
from local_skydive.overlay.confirm_dialog import ConfirmationCard
from local_skydive.overlay.hud import SkydiveHudPill
from local_skydive.safety.input_monitor import GlobalInputMonitor
from local_skydive.vision.capture import ScreenStream
from local_skydive.vision.coordinates import CoordinateMapper
from local_skydive.voice.stt import LocalVoiceListener
from local_skydive.voice.tts import LocalVoiceSpeaker


class _UiBridge(QObject):
    """Thread-safe Qt signal bridge from background worker threads into GUI thread."""

    state_changed = Signal(object, str)
    annotations_received = Signal(object, object)
    clear_annotations = Signal()
    log_received = Signal(str)
    metrics_received = Signal(object)
    confirmation_requested = Signal(object)
    confirmation_closed = Signal()
    audio_level_changed = Signal(float)


class LocalSkydiveApp:
    """Top-level desktop application controller."""

    def __init__(self, config: AppConfig, *, launch_server: bool = True) -> None:
        self.config = config
        self._launch_server = launch_server

        enable_per_monitor_dpi_awareness()
        self.qt_app = QApplication.instance() or QApplication(sys.argv)
        self.qt_app.setQuitOnLastWindowClosed(False)

        self.screen = ScreenStream(config.vision)
        self.server = LocalServerManager(config)
        self.vlm = VLMClient(config)
        self.speaker = LocalVoiceSpeaker(config.voice)

        self.bridge = _UiBridge()
        self.canvas = SkydiveOverlayCanvas(self.screen.virtual_desktop, config.theme)
        self.confirm_card = ConfirmationCard(self.screen.virtual_desktop, config.theme)
        self.hud = SkydiveHudPill(config, self.screen.virtual_desktop)

        callbacks = OrchestratorCallbacks(
            on_state_changed=lambda st, d: self.bridge.state_changed.emit(st, d),
            on_annotations=lambda anns, m: self.bridge.annotations_received.emit(anns, m),
            on_clear_annotations=lambda: self.bridge.clear_annotations.emit(),
            on_speech=self._on_speech,
            on_log=lambda msg: self.bridge.log_received.emit(msg),
            on_metrics=lambda met: self.bridge.metrics_received.emit(met),
            on_confirmation_request=lambda req: self.bridge.confirmation_requested.emit(req),
            on_confirmation_closed=lambda: self.bridge.confirmation_closed.emit(),
            on_ai_acting_changed=self._on_ai_acting_changed,
        )
        self.orchestrator = SkydiveOrchestrator(
            config=config,
            screen=self.screen,
            vlm=self.vlm,
            callbacks=callbacks,
        )
        self.input_monitor = GlobalInputMonitor(
            on_human_override=self._on_human_override,
            on_double_escape=self._on_double_escape,
            mouse_threshold_px=config.safety.human_override_mouse_px,
            double_esc_window_ms=config.safety.double_esc_window_ms,
        )
        self.voice_listener = LocalVoiceListener(
            config=config.voice,
            on_transcript=self._on_voice_transcript,
            on_speech_start=self.speaker.cancel_current,
            on_level=lambda lvl: self.bridge.audio_level_changed.emit(lvl),
            on_status=lambda s: self.bridge.log_received.emit(s),
        )

        self._wire_signals()

        self._vram_timer = QTimer()
        self._vram_timer.setInterval(4000)
        self._vram_timer.timeout.connect(self._refresh_vram_badge)
        self._last_metrics: InferenceMetrics | None = None

    def _wire_signals(self) -> None:
        self.bridge.state_changed.connect(self._handle_state_changed)
        self.bridge.annotations_received.connect(self._handle_annotations)
        self.bridge.clear_annotations.connect(self.canvas.clear_annotations)
        self.bridge.log_received.connect(self.hud.append_log)
        self.bridge.metrics_received.connect(self._handle_metrics)
        self.bridge.confirmation_requested.connect(self.confirm_card.show_request)
        self.bridge.confirmation_closed.connect(self.confirm_card.hide)
        self.bridge.audio_level_changed.connect(self.hud.set_audio_level)

        self.confirm_card.decided.connect(self.orchestrator.resolve_confirmation)
        self.hud.command_submitted.connect(lambda txt: self.orchestrator.submit_user_input(txt, source="text"))
        self.hud.stop_clicked.connect(lambda: self._on_double_escape())
        self.hud.mic_toggled.connect(self._handle_mic_toggle)
        self.hud.mode_changed.connect(lambda m: self.orchestrator.set_mode(InteractionMode(m)))
        self.hud.profile_changed.connect(self._handle_profile_switch)
        self.hud.pointer_speed_changed.connect(self._handle_speed_changed)
        self.hud.theme_changed.connect(self._handle_theme_changed)
        self.hud.safety_option_changed.connect(self._handle_safety_toggle)
        self.hud.clear_overlay_clicked.connect(self.canvas.clear_annotations)
        self.hud.quit_clicked.connect(self.shutdown)

    def _on_speech(self, text: str) -> None:
        self.bridge.log_received.emit(f"Skydive: {text}")
        self.speaker.speak(text, interrupt=True)

    def _on_ai_acting_changed(self, acting: bool) -> None:
        if acting:
            self.input_monitor.arm_ai_acting()
        else:
            self.input_monitor.disarm_ai_acting()

    def _on_human_override(self, reason: str) -> None:
        self.speaker.cancel_current()
        self.orchestrator.trigger_human_override(reason)

    def _on_double_escape(self) -> None:
        self.speaker.cancel_current()
        self.orchestrator.abort_session("Stopped by user (Esc×2 / Stop button)")

    def _on_voice_transcript(self, text: str) -> None:
        self.bridge.log_received.emit(f"Voice heard: {text}")
        self.orchestrator.submit_user_input(text, source="voice")

    def _handle_state_changed(self, state: SessionState, detail: str) -> None:
        self.hud.set_state(state, detail)
        self.canvas.set_active_glow(state in {SessionState.SEEING, SessionState.THINKING, SessionState.ACTING})

    def _handle_annotations(self, anns: list[AnnotationSpec], mapper: CoordinateMapper) -> None:
        self.canvas.add_annotations(anns, mapper)

    def _handle_metrics(self, metrics: InferenceMetrics) -> None:
        self._last_metrics = metrics
        self._refresh_vram_badge()

    def _refresh_vram_badge(self) -> None:
        parts: list[str] = []
        if self._last_metrics is not None:
            parts.append(
                f"{self._last_metrics.ttft_ms:.0f}ms TTFT • {self._last_metrics.tokens_per_sec:.1f} tok/s"
            )
        vram = query_gpu_vram_mb()
        if vram is not None:
            parts.append(f"VRAM {vram[0] / 1024:.1f}/{vram[1] / 1024:.0f} GB")
        self.hud.set_metrics_text("  |  ".join(parts))

    def _handle_mic_toggle(self, enabled: bool) -> None:
        if enabled:
            if not self.voice_listener.is_running:
                self.config.voice.enabled = True
                self.voice_listener.start()
            self.voice_listener.set_muted(False)
        else:
            self.voice_listener.set_muted(True)

    def _handle_speed_changed(self, speed: float) -> None:
        self.config.control.pointer_speed = speed

    def _handle_theme_changed(self, theme_name: str) -> None:
        theme = PRESET_THEMES.get(theme_name)
        if theme:
            self.config.theme = theme
            self.canvas.set_theme(theme)
            self.hud.apply_theme(theme)
            self.confirm_card.apply_theme(theme)

    def _handle_safety_toggle(self, key: str, value: bool) -> None:
        if key == "confirm_high_stakes":
            self.config.safety.confirm_high_stakes = value
        elif key == "block_terminals":
            self.config.safety.block_terminals = value
        elif key == "tts_enabled":
            self.config.voice.tts_enabled = value
            if not value:
                self.speaker.cancel_current()

    def _handle_profile_switch(self, profile_id: str) -> None:
        if not self._launch_server:
            self.config.active_profile = profile_id
            return
        threading.Thread(
            target=self._start_model_async,
            args=(profile_id,),
            name="skydive-model-switch",
            daemon=True,
        ).start()

    def _start_model_async(self, profile_id: str) -> None:
        self.bridge.state_changed.emit(SessionState.STARTING_MODEL, f"Loading {profile_id}...")
        try:
            self.server.ensure_started(profile_id)
            self.bridge.log_received.emit(f"Local inference ready: {profile_id}")
            self.bridge.state_changed.emit(SessionState.IDLE, f"Ready ({profile_id})")
        except Exception as exc:
            self.bridge.log_received.emit(f"Failed starting {profile_id}: {exc}")
            self.bridge.state_changed.emit(SessionState.ERROR, str(exc))

    def run(self) -> int:
        self.canvas.show()
        self.hud.show()
        self.screen.start()
        self.input_monitor.start()
        self.speaker.start()
        self.orchestrator.start()
        self._vram_timer.start()
        self._refresh_vram_badge()

        if self.config.voice.enabled:
            self.voice_listener.start()

        if self._launch_server:
            threading.Thread(
                target=self._start_model_async,
                args=(self.config.active_profile,),
                name="skydive-model-init",
                daemon=True,
            ).start()
        else:
            self.hud.set_state(SessionState.IDLE, f"Attached to {self.config.api_base_url}")

        return int(self.qt_app.exec())

    def shutdown(self) -> None:
        self._vram_timer.stop()
        self.orchestrator.stop()
        self.voice_listener.stop()
        self.speaker.stop()
        self.input_monitor.stop()
        self.screen.stop()
        self.server.stop()
        self.confirm_card.close()
        self.hud.close()
        self.canvas.close()
        self.qt_app.quit()
