"""Unified PySide6 desktop application wiring Skydive overlay, HUD, voice, safety, and local Qwen."""

from __future__ import annotations

import ctypes
import os
import sys
import threading
from pathlib import Path

from PySide6.QtCore import QObject, QThread, QTimer, Signal
from PySide6.QtWidgets import QApplication, QToolTip

from local_skydive.agent.orchestrator import (
    ConfirmationRequest,
    OrchestratorCallbacks,
    SkydiveOrchestrator,
)
from local_skydive.backend.server_manager import LocalServerManager, query_gpu_vram_mb
from local_skydive.backend.vlm_client import InferenceMetrics, VLMClient
from local_skydive.config import PRESET_THEMES, AppConfig, save_user_preferences
from local_skydive.control.win32_input import enable_per_monitor_dpi_awareness
from local_skydive.control.window_info import (
    get_window_pid,
    is_current_process_elevated,
    is_usable_external_window,
)
from local_skydive.models import AnnotationSpec, InteractionMode, SessionState
from local_skydive.overlay.canvas import SkydiveOverlayCanvas
from local_skydive.overlay.confirm_dialog import ConfirmationCard
from local_skydive.overlay.hud import SkydiveHudPill
from local_skydive.overlay.win32_window import (
    get_qt_logical_desktop,
    get_qt_screen_mappings,
    set_window_click_through,
)
from local_skydive.safety.input_monitor import GlobalInputMonitor
from local_skydive.session_log import SessionLogStore
from local_skydive.vision.capture import ScreenStream
from local_skydive.vision.coordinates import CoordinateMapper
from local_skydive.voice.stt import LocalVoiceListener
from local_skydive.voice.tts import LocalVoiceSpeaker


class _UiBridge(QObject):
    """Thread-safe Qt signal bridge from background worker threads into GUI thread."""

    state_changed = Signal(object, str)
    annotations_received = Signal(object, object)
    screen_text_received = Signal(str)
    clear_annotations = Signal()
    log_received = Signal(str)
    metrics_received = Signal(object)
    confirmation_requested = Signal(object)
    confirmation_closed = Signal()
    audio_level_changed = Signal(float)
    vram_updated = Signal(object)
    cursor_moved = Signal(int, int)
    invoke_hud = Signal()
    profile_synced = Signal(str)
    hud_passthrough_requested = Signal(int, bool)
    focus_yield_requested = Signal(int)


class LocalSkydiveApp:
    """Top-level desktop application controller."""

    def __init__(
        self,
        config: AppConfig,
        *,
        launch_server: bool = True,
        persist_prefs: bool = True,
        log_dir: Path | None = None,
        persist_logs: bool | None = None,
    ) -> None:
        self.config = config
        self._launch_server = launch_server
        self._persist_prefs = persist_prefs
        self._shutting_down = False
        self._switch_lock = threading.Lock()
        self._vram_poll_inflight = threading.Event()
        self._confirm_closed_event = threading.Event()
        self._hud_passthrough_lock = threading.Lock()
        self._hud_passthrough_event = threading.Event()
        self._hud_passthrough_ok = False
        self._hud_passthrough_seq = 0
        self._focus_yield_lock = threading.Lock()
        self._focus_yield_event = threading.Event()
        self._focus_yield_ok = False
        self._focus_yield_seq = 0
        self._last_vram: tuple[int, int] | None = None

        enable_per_monitor_dpi_awareness()
        self.qt_app = QApplication.instance() or QApplication(sys.argv)
        self.qt_app.setQuitOnLastWindowClosed(False)

        self.screen = ScreenStream(config.vision)
        self._logical_desktop = get_qt_logical_desktop(self.screen.virtual_desktop)
        self._screen_mappings = get_qt_screen_mappings()
        self.server = LocalServerManager(config)
        self.vlm = VLMClient(config)
        self.speaker = LocalVoiceSpeaker(config.voice)

        effective_persist_logs = persist_prefs if persist_logs is None else persist_logs
        vdesk = self.screen.virtual_desktop
        self.session_log = SessionLogStore(
            log_dir=log_dir,
            max_sessions=config.max_session_logs,
            enabled=effective_persist_logs,
            session_metadata={
                "elevated": is_current_process_elevated(),
                "profile": config.active_profile,
                "mode": config.initial_mode,
                "desktop": f"{vdesk.width}x{vdesk.height} ({vdesk.left},{vdesk.top})",
            },
        )

        self.bridge = _UiBridge()
        self.canvas = SkydiveOverlayCanvas(
            self.screen.virtual_desktop,
            config.theme,
            logical_desktop=self._logical_desktop,
            screen_mappings=self._screen_mappings,
        )
        self.confirm_card = ConfirmationCard(
            self.screen.virtual_desktop,
            config.theme,
            logical_desktop=self._logical_desktop,
            screen_mappings=self._screen_mappings,
        )
        self.hud = SkydiveHudPill(
            config,
            self.screen.virtual_desktop,
            logical_desktop=self._logical_desktop,
            screen_mappings=self._screen_mappings,
        )

        callbacks = OrchestratorCallbacks(
            on_state_changed=self._on_state_changed,
            on_annotations=lambda anns, m: self.bridge.annotations_received.emit(anns, m),
            on_clear_annotations=lambda: self.bridge.clear_annotations.emit(),
            on_speech=self._on_speech,
            on_log=self._on_log,
            on_debug_log=lambda msg: self.session_log.write("DEBUG", msg),
            on_metrics=lambda met: self.bridge.metrics_received.emit(met),
            on_confirmation_request=self._on_confirmation_request,
            on_confirmation_closed=self._on_confirmation_closed,
            on_ai_acting_changed=self._on_ai_acting_changed,
            on_cursor_step=lambda x, y: self.bridge.cursor_moved.emit(x, y),
        )
        self.orchestrator = SkydiveOrchestrator(
            config=config,
            screen=self.screen,
            vlm=self.vlm,
            callbacks=callbacks,
            own_focus_yielder=self._yield_hud_focus,
            hud_passthrough_handler=self._set_hud_passthrough,
        )
        self.input_monitor = GlobalInputMonitor(
            on_human_override=self._on_human_override,
            on_double_escape=self._on_double_escape,
            on_invoke_hotkey=lambda: self.bridge.invoke_hud.emit(),
            on_external_foreground_changed=self._on_external_foreground_changed,
            mouse_threshold_px=config.safety.human_override_mouse_px,
            double_esc_window_ms=config.safety.double_esc_window_ms,
        )
        self.voice_listener = LocalVoiceListener(
            config=config.voice,
            on_transcript=self._on_voice_transcript,
            on_level=lambda lvl: self.bridge.audio_level_changed.emit(lvl),
            on_status=self._on_log,
            is_tts_speaking=lambda: False,
        )

        self._wire_signals()

        self._vram_timer = QTimer()
        self._vram_timer.setInterval(4000)
        self._vram_timer.timeout.connect(self._refresh_vram_badge)
        self._last_metrics: InferenceMetrics | None = None

    def _wire_signals(self) -> None:
        self.bridge.state_changed.connect(self._handle_state_changed)
        self.bridge.annotations_received.connect(self._handle_annotations)
        self.bridge.screen_text_received.connect(self.canvas.show_screen_text)
        self.bridge.clear_annotations.connect(self.canvas.clear_annotations)
        self.bridge.log_received.connect(self.hud.append_log)
        self.bridge.metrics_received.connect(self._handle_metrics)
        self.bridge.confirmation_requested.connect(self.confirm_card.show_request)
        self.bridge.confirmation_closed.connect(self._handle_confirmation_closed)
        self.bridge.audio_level_changed.connect(self.hud.set_audio_level)
        self.bridge.vram_updated.connect(self._on_vram_updated)
        self.bridge.cursor_moved.connect(self.canvas.update_ghost_cursor)
        self.bridge.invoke_hud.connect(self.hud.focus_command_input)
        self.bridge.profile_synced.connect(self.hud.set_profile)
        self.bridge.hud_passthrough_requested.connect(self._handle_hud_passthrough)
        self.bridge.focus_yield_requested.connect(self._handle_focus_yield)

        self.confirm_card.decided.connect(self._handle_confirmation_decided)
        self.hud.command_submitted.connect(lambda txt: self.orchestrator.submit_user_input(txt, source="text"))
        self.hud.resume_clicked.connect(lambda: self.orchestrator.resume_paused_task(source="hud"))
        self.hud.stop_clicked.connect(lambda: self._on_double_escape())
        self.hud.mic_toggled.connect(self._handle_mic_toggle)
        self.hud.mode_changed.connect(self._handle_mode_changed)
        self.hud.speed_mode_changed.connect(self._handle_speed_mode_changed)
        self.hud.profile_changed.connect(self._handle_profile_switch)
        self.hud.pointer_speed_changed.connect(self._handle_speed_changed)
        self.hud.theme_changed.connect(self._handle_theme_changed)
        self.hud.safety_option_changed.connect(self._handle_safety_toggle)
        self.hud.custom_instructions_changed.connect(self._handle_custom_instructions_changed)
        self.hud.clear_overlay_clicked.connect(self._handle_clear_session)
        self.hud.open_logs_clicked.connect(self._handle_open_logs)
        self.hud.quit_clicked.connect(self.shutdown)

    def _on_state_changed(self, state: SessionState, detail: str) -> None:
        self.session_log.write("STATE", f"{state.value}: {detail}" if detail else state.value)
        self.bridge.state_changed.emit(state, detail)

    def _on_log(self, msg: str) -> None:
        self.session_log.write("LOG", msg)
        self.bridge.log_received.emit(msg)

    def _on_confirmation_request(self, req: ConfirmationRequest) -> None:
        self.hud.remember_external_foreground()
        self.session_log.write(
            "CONFIRM",
            f"Requested ({req.decision.rule_id or 'confirm'}) at ({req.screen_x},{req.screen_y}): "
            f"{req.decision.requires_summary or req.decision.reason}",
        )
        self.bridge.confirmation_requested.emit(req)

    def _on_external_foreground_changed(self, hwnd: int) -> None:
        """Track live external foreground windows via WinEventHook so HUD focus yield never goes stale."""
        if self._shutting_down or hwnd <= 0:
            return
        try:
            if is_usable_external_window(hwnd, os.getpid(), allow_shell=False):
                self.hud.note_external_hwnd(hwnd, from_live_tracker=True)
        except Exception:
            pass

    def _yield_hud_focus(self) -> bool:
        """Yield Windows foreground focus away from Local Skydive's HUD on the GUI thread."""
        if self._shutting_down or self.hud.is_user_typing_input():
            return False
        with self._focus_yield_lock:
            if self._shutting_down:
                return False
            self._focus_yield_seq += 1
            seq = self._focus_yield_seq
            if QThread.currentThread() == self.qt_app.thread():
                self._handle_focus_yield(seq)
                return self._focus_yield_ok
            self._focus_yield_ok = False
            self._focus_yield_event.clear()
            self.bridge.focus_yield_requested.emit(seq)
            signaled = self._focus_yield_event.wait(timeout=0.25)
            ok = bool(signaled and self._focus_yield_ok)
            if not signaled:
                self._focus_yield_seq += 1
            return ok

    def _handle_focus_yield(self, seq: int) -> None:
        ok = False
        try:
            if (
                seq == self._focus_yield_seq
                and not self._shutting_down
                and not self.hud.is_user_typing_input()
                and not self.hud._has_open_popup()
            ):
                ok = self.hud.yield_focus_to_previous_window()
        except Exception:
            ok = False
        finally:
            if seq == self._focus_yield_seq:
                self._focus_yield_ok = ok
                self._focus_yield_event.set()

    def _set_hud_passthrough(self, enabled: bool) -> bool:
        """Temporarily make the capture-excluded HUD click-through on the GUI thread for occluded targets."""
        if self._shutting_down and enabled:
            return False
        with self._hud_passthrough_lock:
            self._hud_passthrough_seq += 1
            seq = self._hud_passthrough_seq
            if QThread.currentThread() == self.qt_app.thread():
                self._handle_hud_passthrough(seq, enabled)
                return self._hud_passthrough_ok
            self._hud_passthrough_ok = False
            self._hud_passthrough_event.clear()
            self.bridge.hud_passthrough_requested.emit(seq, enabled)
            signaled = self._hud_passthrough_event.wait(timeout=0.25)
            ok = bool(signaled and self._hud_passthrough_ok)
            if enabled and not ok:
                # Cancel any delayed in-flight enable and enqueue a fail-safe restore so the HUD
                # can never be stranded in click-through mode after a GUI-thread hiccup/timeout.
                self._hud_passthrough_seq += 1
                self.bridge.hud_passthrough_requested.emit(self._hud_passthrough_seq, False)
            return ok

    def _handle_hud_passthrough(self, seq: int, enabled: bool) -> None:
        ok = False
        try:
            if enabled and (seq != self._hud_passthrough_seq or self._shutting_down):
                hwnd = int(self.hud.internalWinId())
                if hwnd:
                    set_window_click_through(hwnd, False)
                ok = False
            elif enabled and not self.hud.isVisible():
                ok = False
            else:
                if enabled:
                    QToolTip.hideText()
                    hwnd = int(self.hud.winId())
                else:
                    hwnd = int(self.hud.winId()) if self.hud.isVisible() else int(self.hud.internalWinId())
                ok = set_window_click_through(hwnd, enabled) if hwnd else (not enabled)
        except Exception:
            ok = False
        finally:
            if seq == self._hud_passthrough_seq:
                self._hud_passthrough_ok = ok
                self._hud_passthrough_event.set()

    def _handle_confirmation_decided(self, approved: bool) -> None:
        self.session_log.write("CONFIRM", f"Card decision: {'approved' if approved else 'denied'}")
        self.orchestrator.resolve_confirmation(approved)

    def _handle_open_logs(self) -> None:
        try:
            self.session_log.log_dir.mkdir(parents=True, exist_ok=True)
            os.startfile(str(self.session_log.log_dir))  # type: ignore[attr-defined]
        except Exception as exc:
            self._on_log(f"Could not open logs folder ({self.session_log.log_dir}): {exc}")

    def _on_confirmation_closed(self) -> None:
        """Hide ConfirmationCard on GUI thread and wait briefly so approved actions never race it."""
        self._confirm_closed_event.clear()
        self.bridge.confirmation_closed.emit()
        if QThread.currentThread() != self.qt_app.thread():
            self._confirm_closed_event.wait(timeout=0.2)

    def _handle_confirmation_closed(self) -> None:
        self.confirm_card.hide()
        try:
            if self.hud.isVisible():
                fg = int(ctypes.windll.user32.GetForegroundWindow() or 0)
                if fg == 0 or get_window_pid(fg) == os.getpid():
                    self.hud.yield_focus_to_previous_window()
        except Exception:
            pass
        self._confirm_closed_event.set()

    def _on_speech(self, text: str) -> None:
        """Render Skydive replies as crisp basic text on screen (original Skydive never talks)."""
        self.session_log.write("SCREEN_TEXT", text)
        self.bridge.log_received.emit(f"Skydive: {text}")
        self.bridge.screen_text_received.emit(text)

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
        self.session_log.write("VOICE", text)
        self.bridge.log_received.emit(f"Voice heard: {text}")
        self.orchestrator.submit_user_input(text, source="voice")

    def _handle_state_changed(self, state: SessionState, detail: str) -> None:
        self.hud.set_state(state, detail)
        self.canvas.set_active_glow(state in {SessionState.SEEING, SessionState.THINKING, SessionState.ACTING})

    def _handle_annotations(self, anns: list[AnnotationSpec], mapper: CoordinateMapper) -> None:
        self.canvas.add_annotations(anns, mapper)

    def set_mode(self, mode: InteractionMode) -> None:
        """Synchronize operating mode across both orchestrator and HUD."""
        self.config.initial_mode = mode.value  # type: ignore[assignment]
        self.orchestrator.set_mode(mode)
        self.hud.set_mode(mode)

    def _handle_mode_changed(self, mode_str: str) -> None:
        self.config.initial_mode = mode_str  # type: ignore[assignment]
        self.orchestrator.set_mode(InteractionMode(mode_str))

    def _save_prefs(self) -> None:
        if self._persist_prefs:
            save_user_preferences(self.config)

    def _handle_metrics(self, metrics: InferenceMetrics) -> None:
        self._last_metrics = metrics
        self._render_metrics_badge()
        self._refresh_vram_badge()

    def _on_vram_updated(self, vram: tuple[int, int] | None) -> None:
        self._last_vram = vram
        self._render_metrics_badge()

    def _render_metrics_badge(self) -> None:
        parts: list[str] = []
        if self._last_metrics is not None:
            parts.append(
                f"{self._last_metrics.ttft_ms:.0f}ms TTFT • {self._last_metrics.tokens_per_sec:.1f} tok/s"
            )
        if self._last_vram is not None:
            parts.append(f"VRAM {self._last_vram[0] / 1024:.1f}/{self._last_vram[1] / 1024:.0f} GB")
        self.hud.set_metrics_text("  |  ".join(parts))

    def _refresh_vram_badge(self) -> None:
        """Query nvidia-smi off the Qt GUI thread so the HUD never stalls."""
        if self._shutting_down or self._vram_poll_inflight.is_set():
            return
        self._vram_poll_inflight.set()

        def _poll() -> None:
            try:
                vram = query_gpu_vram_mb()
                if not self._shutting_down:
                    self.bridge.vram_updated.emit(vram)
            finally:
                self._vram_poll_inflight.clear()

        threading.Thread(target=_poll, name="skydive-vram-poll", daemon=True).start()

    def _handle_clear_session(self) -> None:
        self.canvas.clear_annotations()
        self.orchestrator.clear_session_memory()

    def _handle_mic_toggle(self, enabled: bool) -> None:
        if enabled:
            if not self.voice_listener.is_running:
                self.config.voice.enabled = True
                if not self.voice_listener.start():
                    self.config.voice.enabled = False
                    self.voice_listener.set_muted(True)
                    self.hud.set_mic_active(False)
                    self.hud.set_audio_level(0.0)
                    return
            self.voice_listener.set_muted(False)
        else:
            self.voice_listener.set_muted(True)
            self.hud.set_audio_level(0.0)

    def _handle_speed_changed(self, speed: float) -> None:
        self.config.control.pointer_speed = speed
        self._save_prefs()

    def _handle_speed_mode_changed(self, speed_mode: str) -> None:
        if speed_mode in ("default", "fastest"):
            self.config.control.speed_mode = speed_mode  # type: ignore[assignment]
            self._save_prefs()
            self._on_log(f"Speed mode: {speed_mode.upper()}")

    def _handle_theme_changed(self, theme_name: str) -> None:
        theme = PRESET_THEMES.get(theme_name)
        if theme:
            self.config.theme = theme
            self.canvas.set_theme(theme)
            self.hud.apply_theme(theme)
            self.confirm_card.apply_theme(theme)
            self._save_prefs()

    def _handle_safety_toggle(self, key: str, value: bool) -> None:
        if key == "confirm_high_stakes":
            self.config.safety.confirm_high_stakes = value
        elif key == "block_terminals":
            self.config.safety.block_terminals = value
        elif key == "tts_enabled":
            self.config.voice.tts_enabled = value
            if value:
                self.speaker.start()
            else:
                self.speaker.cancel_current()
        self._save_prefs()

    def _handle_custom_instructions_changed(self, text: str) -> None:
        self.config.custom_instructions = text[:1000]
        self._save_prefs()
        self.bridge.log_received.emit("Updated custom instructions")

    def _handle_profile_switch(self, profile_id: str) -> None:
        self.orchestrator.abort_session(f"Switching model profile to {profile_id}")
        if not self._launch_server:
            self.config.active_profile = profile_id
            self._save_prefs()
            return
        threading.Thread(
            target=self._start_model_async,
            args=(profile_id,),
            name="skydive-model-switch",
            daemon=True,
        ).start()

    def _start_model_async(self, profile_id: str) -> None:
        with self._switch_lock:
            if self._shutting_down:
                return
            self.bridge.state_changed.emit(SessionState.STARTING_MODEL, f"Loading {profile_id}...")
            try:
                self.server.ensure_started(profile_id)
                self._save_prefs()
                self.bridge.log_received.emit(f"Local inference ready: {profile_id}")
                self.session_log.write("LOG", f"Local inference ready: {profile_id}")
                self.bridge.state_changed.emit(SessionState.IDLE, f"Ready ({profile_id})")
                self._refresh_vram_badge()
            except Exception as exc:
                if self._shutting_down:
                    return
                self.bridge.profile_synced.emit(self.config.active_profile)
                self.session_log.write("ERROR", f"Failed starting {profile_id}: {exc}")
                self.bridge.log_received.emit(f"Failed starting {profile_id}: {exc}")
                self.bridge.state_changed.emit(SessionState.ERROR, str(exc))

    def run(self) -> int:
        self.hud.remember_external_foreground()
        self.canvas.show()
        self.hud.show()
        if self.session_log.path is not None:
            self.hud.append_log(f"Session log: {self.session_log.path}")
        self.screen.start()
        self.input_monitor.start()
        self.orchestrator.start()
        self._vram_timer.start()
        self._refresh_vram_badge()

        if self.config.voice.enabled and not self.voice_listener.start():
            self.config.voice.enabled = False
            self.hud.set_mic_active(False)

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
        self._shutting_down = True
        self._focus_yield_event.set()
        self._hud_passthrough_event.set()
        self._confirm_closed_event.set()
        self._vram_timer.stop()
        self.orchestrator.stop()
        self.voice_listener.stop()
        self.speaker.stop()
        self.input_monitor.stop()
        self.screen.stop()
        self.server.stop()
        self.session_log.close()
        try:
            hwnd = int(self.hud.internalWinId())
            if hwnd:
                set_window_click_through(hwnd, False)
        except Exception:
            pass
        self.confirm_card.close()
        self.hud.close()
        self.canvas.close()
        self.qt_app.quit()
