"""Real-time reactive Skydive orchestrator tying vision, VLM, safety, overlay, voice, and OS input."""

from __future__ import annotations

import math
import queue
import re
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from local_skydive.agent.parser import parse_agent_turn
from local_skydive.agent.prompts import build_observation_user_message, build_system_prompt
from local_skydive.backend.vlm_client import InferenceMetrics, VLMClient
from local_skydive.config import AppConfig
from local_skydive.control.app_launcher import (
    InstalledApp,
    LaunchResult,
    launch_windows_app,
    resolve_app_target,
)
from local_skydive.control.win32_input import Win32Controller
from local_skydive.control.window_info import (
    get_foreground_window_context,
    get_uia_element_at_point,
    get_uia_element_name_at_point,
    get_window_context_at_point,
    probe_uia_elements_at_points,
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
    SessionState,
    WindowContext,
)
from local_skydive.safety.guard import SafetyGuard, is_global_shell_hotkey
from local_skydive.vision.annotations import refine_annotations
from local_skydive.vision.capture import ScreenStream
from local_skydive.vision.coordinates import CoordinateMapper

CONFIRM_YES_WORDS = frozenset({"yes", "yeah", "yep", "approve", "approved", "confirm", "go", "go ahead", "ok", "okay", "do it", "proceed"})
CONFIRM_NO_WORDS = frozenset({"no", "nope", "deny", "denied", "cancel", "stop", "abort", "don't", "dont", "reject"})
RESUME_WORDS = frozenset({"resume", "continue", "keep going", "carry on", "go on", "resume task", "continue task"})
MAX_SESSION_MEMORY = 12

_SPEECH_REQUEST_RE = re.compile(
    r"\?|\b(?:what(?:'s|s)?|how|why|who|when|which|tell\s+me|read\b|explain|describe|summarize|answer|say\b|speak\b|is\s+there|are\s+there|do\s+i|can\s+i)\b",
    re.IGNORECASE,
)


def _goal_requests_speech(goal: str) -> bool:
    """Return True if the user explicitly asked a question or requested a verbal answer."""
    return bool(_SPEECH_REQUEST_RE.search(goal or ""))


@dataclass
class ConfirmationRequest:
    action: ActionSpec
    decision: SafetyDecision
    screen_x: int
    screen_y: int


@dataclass
class _PausedTask:
    goal: str
    history: list[str]
    step_offset: int
    source: str


@dataclass
class _QueuedTask:
    goal: str
    source: str
    resume_history: list[str] | None = None
    step_offset: int = 0


def _find_uia_element_name(ui_elements: list[dict[str, object]], px: int, py: int) -> str:
    """Return the best matching UIA element name containing or nearest to physical point (px, py)."""
    if not ui_elements:
        return ""
    best_rect_name = ""
    best_rect_area: int | None = None
    no_rect_elements: list[dict[str, object]] = []
    for el in ui_elements:
        name = str(el.get("name", "") or "").strip()
        if not name:
            continue
        rect = el.get("rect")
        if isinstance(rect, (list, tuple)) and len(rect) == 4:
            try:
                left, top, right, bottom = (
                    int(rect[0]),
                    int(rect[1]),
                    int(rect[2]),
                    int(rect[3]),
                )
            except (TypeError, ValueError):
                no_rect_elements.append(el)
                continue
            if left <= px <= right and top <= py <= bottom:
                area = max(1, (right - left) * (bottom - top))
                if best_rect_area is None or area < best_rect_area:
                    best_rect_area = area
                    best_rect_name = name
        else:
            no_rect_elements.append(el)
    if best_rect_name:
        return best_rect_name

    # Only use center-point proximity fallback for elements lacking an explicit bounding rect,
    # so clicking near (but outside) a neighboring rect-bearing button never shadows ElementFromPoint.
    best_dist = 48.0
    best_name = ""
    for el in no_rect_elements:
        name = str(el.get("name", "") or "").strip()
        if not name or "cx" not in el or "cy" not in el:
            continue
        try:
            cx = int(el["cx"])  # type: ignore[arg-type]
            cy = int(el["cy"])  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        dist = math.hypot(px - cx, py - cy)
        if dist <= best_dist:
            best_dist = dist
            best_name = name
    return best_name


@dataclass
class OrchestratorCallbacks:
    on_state_changed: Callable[[SessionState, str], None] | None = None
    on_annotations: Callable[[list[AnnotationSpec], CoordinateMapper], None] | None = None
    on_clear_annotations: Callable[[], None] | None = None
    on_speech: Callable[[str], None] | None = None
    on_log: Callable[[str], None] | None = None
    on_metrics: Callable[[InferenceMetrics], None] | None = None
    on_confirmation_request: Callable[[ConfirmationRequest], None] | None = None
    on_confirmation_closed: Callable[[], None] | None = None
    on_ai_acting_changed: Callable[[bool], None] | None = None
    on_cursor_step: Callable[[int, int], None] | None = None


class SkydiveOrchestrator:
    """Executes real-time vision->safety->annotate->act loops with live interruption and voice/text parity."""

    def __init__(
        self,
        config: AppConfig,
        screen: ScreenStream,
        vlm: VLMClient,
        controller: Win32Controller | None = None,
        safety_guard: SafetyGuard | None = None,
        callbacks: OrchestratorCallbacks | None = None,
        window_provider: Callable[..., WindowContext] | None = None,
        point_window_provider: Callable[[int, int], WindowContext] | None = None,
        point_element_provider: Callable[[int, int], str] | None = None,
        point_element_info_provider: Callable[[int, int], dict[str, object] | None] | None = None,
        points_element_info_provider: Callable[[Sequence[tuple[int, int]]], list[dict[str, object] | None]] | None = None,
        window_focus_restorer: Callable[[int], bool] | None = None,
        app_launcher: Callable[[str, bool], LaunchResult] | None = None,
        app_resolver: Callable[[str], InstalledApp | None] | None = None,
    ) -> None:
        self.config = config
        self.screen = screen
        self.vlm = vlm
        self.callbacks = callbacks or OrchestratorCallbacks()
        self.safety_guard = safety_guard or SafetyGuard(config.safety)
        self._window_provider = window_provider or get_foreground_window_context
        self._point_window_provider = point_window_provider or (
            None if window_provider is not None else get_window_context_at_point
        )
        self._point_element_provider = point_element_provider or (
            None if window_provider is not None else get_uia_element_name_at_point
        )
        self._point_element_info_provider = point_element_info_provider or (
            None if window_provider is not None else get_uia_element_at_point
        )
        self._points_element_info_provider = points_element_info_provider or (
            None
            if (window_provider is not None or point_element_info_provider is not None)
            else probe_uia_elements_at_points
        )
        self._window_focus_restorer = window_focus_restorer or (
            None if window_provider is not None else restore_foreground_window
        )
        self._app_launcher = app_launcher or (
            lambda query, block_terminals: launch_windows_app(
                query, block_terminals=block_terminals
            )
        )
        self._app_resolver = app_resolver or (
            None if app_launcher is not None else resolve_app_target
        )

        self._mode: InteractionMode = InteractionMode(config.initial_mode)
        self._state: SessionState = SessionState.IDLE
        self._state_lock = threading.RLock()
        self._ai_acting_armed: bool = False

        # Cancellation / override controls
        self._abort_event = threading.Event()
        self._override_event = threading.Event()
        self._redirect_event = threading.Event()
        self._shutdown_event = threading.Event()

        # Pending inputs, pause/resume state, bounded short-term memory, and confirmation sync
        self._command_queue: queue.Queue[_QueuedTask] = queue.Queue()
        self._pending_redirect: str | None = None
        self._active_task: _PausedTask | None = None
        self._paused_task: _PausedTask | None = None
        self._override_reason: str = ""
        self._resume_pending: bool = False
        self._session_memory: list[str] = []
        self._confirm_event = threading.Event()
        self._confirm_approved: bool = False
        self._waiting_confirm = False

        self.controller = controller or Win32Controller(
            config=config.control,
            abort_check=self._is_interrupted,
            on_cursor_step=self.callbacks.on_cursor_step,
        )

        self._worker_thread: threading.Thread | None = None

    @property
    def mode(self) -> InteractionMode:
        return self._mode

    @property
    def state(self) -> SessionState:
        return self._state

    @property
    def has_paused_task(self) -> bool:
        with self._state_lock:
            return self._paused_task is not None

    @property
    def session_memory(self) -> list[str]:
        with self._state_lock:
            return list(self._session_memory)

    def clear_session_memory(self) -> None:
        """Clear bounded short-term conversational memory and any paused task."""
        reset_to_idle = False
        with self._state_lock:
            self._session_memory.clear()
            self._paused_task = None
            self._resume_pending = False
            if self._state == SessionState.PAUSED_USER_OVERRIDE:
                reset_to_idle = True
        if reset_to_idle:
            self._set_state(SessionState.IDLE, "Session cleared")
        self._emit_log("Cleared short-term session memory")

    def set_mode(self, mode: InteractionMode) -> None:
        with self._state_lock:
            self._mode = mode
            active_running = self._state in {
                SessionState.SEEING,
                SessionState.THINKING,
                SessionState.ACTING,
            }
        if active_running:
            self._set_ai_acting(mode == InteractionMode.ACT)
        self._emit_log(f"Mode switched to {mode.value.upper()}")

    def start(self) -> None:
        if self._worker_thread is not None and self._worker_thread.is_alive():
            return
        self._shutdown_event.clear()
        self._worker_thread = threading.Thread(
            target=self._worker_loop, name="skydive-orchestrator", daemon=True
        )
        self._worker_thread.start()

    def stop(self) -> None:
        self.abort_session("Shutting down")
        self._shutdown_event.set()
        self._command_queue.put(_QueuedTask(goal="__shutdown__", source="system"))
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=3.0)
        self._worker_thread = None

    def submit_user_input(self, text: str, source: str = "text") -> None:
        """Accept natural language input from either voice or text seamlessly at any time."""
        clean = text.strip()
        if not clean:
            return
        low = clean.lower().strip(".!? ")

        # 1. If waiting on a confirmation dialog, allow hands-free voice/text approval or denial!
        with self._state_lock:
            if self._waiting_confirm:
                if low in CONFIRM_YES_WORDS:
                    self.resolve_confirmation(True)
                    return
                if low in CONFIRM_NO_WORDS:
                    self.resolve_confirmation(False)
                    return

            # 2. If paused by human override, allow voice/text "resume"/"continue"
            if self._state == SessionState.PAUSED_USER_OVERRIDE and self._paused_task is not None:
                if low in RESUME_WORDS:
                    self.resume_paused_task(source=source)
                    return
                # Starting a different follow-up request folds paused task into short-term memory
                self._fold_paused_into_memory_locked()
                self._resume_pending = True

            # 3. If currently running a task, live-redirect the active session!
            if self._state in {
                SessionState.SEEING,
                SessionState.THINKING,
                SessionState.ACTING,
            }:
                self._pending_redirect = clean
                self._redirect_event.set()
                self._emit_log(f"Live {source} redirect: {clean}")
                return

        # 4. Otherwise enqueue a new task (run_task clears per-task cancellation flags on start)
        self._command_queue.put(_QueuedTask(goal=clean, source=source))

    def resume_paused_task(self, source: str = "ui", *, run_sync: bool = False) -> bool:
        """Resume a task paused by physical human override with its prior step history intact."""
        with self._state_lock:
            if self._paused_task is None or self._state != SessionState.PAUSED_USER_OVERRIDE:
                return False
            paused = self._paused_task
            self._paused_task = None
            resume_history = list(paused.history) + [
                "User took manual control briefly and resumed the task. Observe the updated screen before continuing."
            ]
            if not run_sync:
                self._resume_pending = True
                self._command_queue.put(
                    _QueuedTask(
                        goal=paused.goal,
                        source=source,
                        resume_history=resume_history,
                        step_offset=paused.step_offset,
                    )
                )

        self._emit_log(f"Resuming paused task ({source}): {paused.goal}")
        if run_sync:
            self.run_task(
                paused.goal,
                source=source,
                resume_history=resume_history,
                step_offset=paused.step_offset,
            )
        return True

    def resolve_confirmation(self, approved: bool) -> None:
        """Resolve an active high-stakes safety confirmation card."""
        with self._state_lock:
            if not self._waiting_confirm:
                return
            self._confirm_approved = approved
            self._confirm_event.set()

    def trigger_human_override(self, reason: str = "User took control") -> None:
        """Immediately pause execution when physical user mouse/keyboard input is detected."""
        with self._state_lock:
            if self._active_task is None or self._state not in {
                SessionState.SEEING,
                SessionState.THINKING,
                SessionState.ACTING,
                SessionState.WAITING_CONFIRMATION,
            }:
                return
            self._override_event.set()
            self._override_reason = reason
            self._paused_task = _PausedTask(
                goal=self._active_task.goal,
                history=list(self._active_task.history),
                step_offset=self._active_task.step_offset,
                source=self._active_task.source,
            )
            if self._waiting_confirm:
                self._confirm_approved = False
                self._confirm_event.set()
        self._set_ai_acting(False)
        self._set_state(SessionState.PAUSED_USER_OVERRIDE, f"Paused: {reason}")
        self._emit_log(f"Human override triggered: {reason}")

    def abort_session(self, reason: str = "Aborted by user (Esc x2)") -> None:
        """Hard-stop the entire active session, cancel in-flight inference, and clear overlays & memory."""
        self._abort_event.set()
        self._override_event.set()
        with self._state_lock:
            self._pending_redirect = None
            self._paused_task = None
            self._resume_pending = False
            self._session_memory.clear()
            if self._waiting_confirm:
                self._confirm_approved = False
                self._confirm_event.set()
        # Drain any pending queued tasks (preserve shutdown sentinel if present)
        preserved: list[_QueuedTask] = []
        while True:
            try:
                queued = self._command_queue.get_nowait()
                if queued.goal == "__shutdown__":
                    preserved.append(queued)
            except queue.Empty:
                break
        for queued in preserved:
            self._command_queue.put(queued)
        self._set_ai_acting(False)
        self.screen.reset_zoom()
        if self.callbacks.on_confirmation_closed:
            self.callbacks.on_confirmation_closed()
        if self.callbacks.on_clear_annotations:
            self.callbacks.on_clear_annotations()
        self._set_state(SessionState.IDLE, reason)
        self._emit_log(reason)

    def _is_interrupted(self) -> bool:
        return (
            self._abort_event.is_set()
            or self._override_event.is_set()
            or self._redirect_event.is_set()
            or self._shutdown_event.is_set()
        )

    def _interruptible_sleep(self, seconds: float) -> None:
        deadline = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < deadline and not self._is_interrupted():
            time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))

    def _wait_for_foreground_change(
        self, prev_hwnd: int, *, max_wait_s: float = 1.0, settle_after_s: float = 0.08
    ) -> bool:
        """Wait interruptibly until a newly opened window or shell menu takes foreground focus."""
        if prev_hwnd <= 0:
            self._interruptible_sleep(min(0.18, max_wait_s))
            return False
        deadline = time.monotonic() + max(0.05, max_wait_s)
        while time.monotonic() < deadline and not self._is_interrupted():
            try:
                cur = self._window_provider(include_uia=False)
                if cur.hwnd > 0 and cur.hwnd != prev_hwnd:
                    if settle_after_s > 0:
                        self._interruptible_sleep(settle_after_s)
                    return True
            except Exception:
                pass
            self._interruptible_sleep(0.03)
        return False

    @staticmethod
    def _concise_block_speech(decision: SafetyDecision) -> str:
        """Keep spoken safety alerts brief while full diagnostics remain in the HUD log."""
        if decision.rule_id == "block_terminal":
            return (
                "Blocked by safety: terminal window is protected. "
                "Uncheck Block Terminals in Skydive Settings to allow it."
            )
        if decision.rule_id == "block_self_modification":
            return "Blocked by safety: Skydive controls are protected."
        if decision.rule_id in {"block_security_process", "block_elevated_uac"}:
            return "Blocked by safety: Windows security dialog is protected."
        if decision.rule_id == "block_destructive_command":
            return "Blocked by safety: destructive command."
        first_sentence = decision.reason.split(".")[0].strip()
        return f"Blocked: {first_sentence[:90]}." if first_sentence else "Action blocked by safety."

    def _set_state(self, state: SessionState, detail: str = "") -> None:
        with self._state_lock:
            self._state = state
        if self.callbacks.on_state_changed:
            self.callbacks.on_state_changed(state, detail)

    def _set_running_state(self, state: SessionState, detail: str = "") -> bool:
        """Transition to an active running state atomically only if not aborted/overridden."""
        with self._state_lock:
            if (
                self._abort_event.is_set()
                or self._override_event.is_set()
                or self._shutdown_event.is_set()
            ):
                return False
            self._state = state
        if self.callbacks.on_state_changed:
            self.callbacks.on_state_changed(state, detail)
        return True

    def _set_ai_acting(self, acting: bool) -> None:
        # Never arm physical takeover watch in non-mutating GUIDE mode
        effective = acting and (self._mode == InteractionMode.ACT)
        with self._state_lock:
            if effective == self._ai_acting_armed:
                return
            self._ai_acting_armed = effective
        if self.callbacks.on_ai_acting_changed:
            self.callbacks.on_ai_acting_changed(effective)

    def _record_session_memory_locked(
        self, goal: str, history: list[str], *, speech: str = "", label: str = "Goal"
    ) -> None:
        actions_preview = "; ".join(history[-4:]) if history else "observed desktop"
        entry = f"{label}: {goal!r} | Steps: {actions_preview}"
        if speech:
            entry += f" | Assistant: {speech[:220]!r}"
        self._session_memory.append(entry)
        if len(self._session_memory) > MAX_SESSION_MEMORY:
            self._session_memory = self._session_memory[-MAX_SESSION_MEMORY:]

    def _fold_paused_into_memory_locked(self) -> None:
        if self._paused_task is not None:
            self._record_session_memory_locked(
                self._paused_task.goal,
                self._paused_task.history,
                label="Paused goal",
            )
            self._paused_task = None

    def _emit_log(self, msg: str) -> None:
        if self.callbacks.on_log:
            self.callbacks.on_log(msg)

    def _emit_speech(self, text: str) -> None:
        if text.strip() and self.callbacks.on_speech:
            self.callbacks.on_speech(text.strip())

    def _worker_loop(self) -> None:
        while not self._shutdown_event.is_set():
            try:
                task = self._command_queue.get(timeout=0.25)
            except queue.Empty:
                continue
            if task.goal == "__shutdown__":
                break
            try:
                self.run_task(
                    task.goal,
                    source=task.source,
                    resume_history=task.resume_history,
                    step_offset=task.step_offset,
                )
            except Exception as exc:
                self._set_ai_acting(False)
                self._set_state(SessionState.ERROR, str(exc))
                self._emit_log(f"Task error: {exc}")

    def _resolve_target_element_name(
        self,
        observed_window: WindowContext,
        target_window: WindowContext | None,
        px: int,
        py: int,
    ) -> str:
        """Resolve UIA element name at physical point (px, py) from cached UIA tree or point probe."""
        if target_window is not None and (
            target_window.is_elevated or target_window.pid == self.safety_guard.own_pid
        ):
            return ""
        same_window = target_window is None or target_window.hwnd in (0, observed_window.hwnd)
        if same_window:
            cached = _find_uia_element_name(observed_window.ui_elements, px, py)
            if cached:
                return cached
        if self._point_element_provider is not None:
            try:
                return str(self._point_element_provider(px, py) or "").strip()
            except Exception:
                return ""
        return ""

    def run_task(
        self,
        goal: str,
        *,
        source: str = "text",
        resume_history: list[str] | None = None,
        step_offset: int = 0,
    ) -> None:
        """Run one complete reactive Skydive task loop synchronously (called on worker thread or in tests)."""
        with self._state_lock:
            self._resume_pending = False
            if resume_history is None and self._paused_task is not None:
                self._fold_paused_into_memory_locked()
            prior_memory = list(self._session_memory)

        self._abort_event.clear()
        self._override_event.clear()
        self._redirect_event.clear()
        self._pending_redirect = None
        self._override_reason = ""
        self.screen.reset_zoom()

        history: list[str] = list(resume_history) if resume_history else []
        current_goal = goal
        consecutive_zooms = 0
        total_zooms = 0
        consecutive_launch_failures = 0
        steps_done = 0
        last_speech = ""
        with self._state_lock:
            self._active_task = _PausedTask(
                goal=current_goal,
                history=history,
                step_offset=step_offset,
                source=source,
            )

        action_word = "Resumed" if resume_history is not None else "Started"
        self._emit_log(f"{action_word} task ({source}, mode={self._mode.value}): {current_goal}")

        # Arm physical human-override watch throughout the ENTIRE active ACT-mode task
        # (SEEING, THINKING, ACTING, action_gap, wait_for_settle) so grabbing mouse/keys
        # always pauses immediately and cancels in-flight VLM inference; never arm in GUIDE mode.
        if self._mode == InteractionMode.ACT:
            self._set_ai_acting(True)

        try:
            for step in range(1, self.config.max_steps_per_task + 1):
                if self._abort_event.is_set() or self._override_event.is_set() or self._shutdown_event.is_set():
                    break

                global_step = step_offset + step
                steps_done = step
                with self._state_lock:
                    if self._active_task is not None:
                        self._active_task.step_offset = global_step

                # Consume any live redirect feedback from voice/text
                interjection: str | None = None
                if self._redirect_event.is_set():
                    with self._state_lock:
                        interjection = self._pending_redirect
                        self._pending_redirect = None
                        self._redirect_event.clear()
                    if interjection:
                        history.append(f"User redirected: {interjection}")

                # 1. SEE: Grab fresh frame from RAM ring buffer + derive exact matching CoordinateMapper
                if not self._set_running_state(SessionState.SEEING, f"Step {global_step}: Observing desktop"):
                    break
                frame = self.screen.latest_frame(max_age_s=0.35)
                mapper = CoordinateMapper(
                    virtual_desktop=frame.virtual_desktop,
                    capture_region=frame.region,
                )
                data_url, img_size = frame.encode_jpeg_base64(
                    max_width=self.config.vision.max_send_width,
                    max_height=self.config.vision.max_send_height,
                    quality=self.config.vision.jpeg_quality,
                )
                window = self._window_provider(
                    include_uia=self.config.vision.include_uia_elements,
                    uia_timeout_ms=self.config.vision.uia_timeout_ms,
                )

                if self._abort_event.is_set() or self._override_event.is_set() or self._shutdown_event.is_set():
                    break
                if self._redirect_event.is_set():
                    continue

                # 2. THINK: Stream VLM plan with instant cancellation support
                if not self._set_running_state(
                    SessionState.THINKING,
                    f"Step {global_step}: Reasoning ({self.config.active_profile})",
                ):
                    break
                messages = [
                    {
                        "role": "system",
                        "content": build_system_prompt(
                            self._mode,
                            custom_instructions=self.config.custom_instructions,
                        ),
                    },
                    build_observation_user_message(
                        goal=current_goal,
                        image_data_url=data_url,
                        image_size=img_size,
                        capture_region=mapper.capture_region,
                        virtual_desktop=mapper.virtual_desktop,
                        window=window,
                        step_index=global_step,
                        recent_history=history,
                        user_interjection=interjection,
                        session_memory=prior_memory,
                    ),
                ]
                cancel_ev = _CompositeCancelEvent(
                    self._abort_event, self._override_event, self._redirect_event, self._shutdown_event
                )
                vlm_res = self.vlm.complete_streaming(messages, cancel_event=cancel_ev)
                if self.callbacks.on_metrics:
                    self.callbacks.on_metrics(vlm_res.metrics)

                if (
                    vlm_res.cancelled
                    or self._abort_event.is_set()
                    or self._override_event.is_set()
                    or self._shutdown_event.is_set()
                    or self._redirect_event.is_set()
                ):
                    if (
                        self._redirect_event.is_set()
                        and not self._abort_event.is_set()
                        and not self._override_event.is_set()
                        and not self._shutdown_event.is_set()
                    ):
                        # Loop immediately with the new redirect instruction!
                        continue
                    break

                turn = parse_agent_turn(vlm_res.content)
                self._emit_log(
                    f"Step {global_step} [{vlm_res.metrics.ttft_ms:.0f}ms TTFT, {vlm_res.metrics.tokens_per_sec:.1f} tok/s]: "
                    f"{turn.thought or turn.speech or '(no summary)'}"
                )

                # 3. Prepare refined annotations & deferred speech
                refined_annotations = refine_annotations(
                    turn.annotations,
                    mapper,
                    window,
                    point_element_info_provider=self._point_element_info_provider,
                    points_element_info_provider=self._points_element_info_provider,
                )
                annotations_emitted = False

                def _emit_turn_annotations(
                    anns: list[AnnotationSpec] = refined_annotations,
                    cur_mapper: CoordinateMapper = mapper,
                ) -> None:
                    nonlocal annotations_emitted
                    if not annotations_emitted and anns and self.callbacks.on_annotations:
                        self.callbacks.on_annotations(anns, cur_mapper)
                        annotations_emitted = True

                # In GUIDE mode, never execute mutating OS input—only allow zoom/clear/done
                actions = turn.actions
                if self._mode == InteractionMode.GUIDE:
                    actions = [
                        a
                        for a in actions
                        if a.type
                        in {
                            ActionType.ZOOM_REGION,
                            ActionType.RESET_ZOOM,
                            ActionType.CLEAR_ANNOTATIONS,
                            ActionType.DONE,
                            ActionType.ASK_USER,
                        }
                    ]

                # Stay silent during autonomous working steps and visual-only Guide highlights
                # unless the user explicitly asked a question or needs_user input is required.
                has_working_actions = any(
                    a.type not in {ActionType.DONE, ActionType.ASK_USER, ActionType.CLEAR_ANNOTATIONS}
                    for a in actions
                )
                has_launch_or_shell_action = any(
                    a.type == ActionType.OPEN_APP or is_global_shell_hotkey(a) for a in actions
                )
                goal_asks_speech = _goal_requests_speech(current_goal)
                pending_speech = turn.speech.strip()
                if self._mode == InteractionMode.ACT and has_working_actions:
                    if turn.status == "continue" or (
                        has_launch_or_shell_action and not goal_asks_speech
                    ):
                        pending_speech = ""
                elif (
                    self._mode == InteractionMode.GUIDE
                    and turn.status == "done"
                    and refined_annotations
                    and not goal_asks_speech
                ):
                    pending_speech = ""

                if not actions:
                    _emit_turn_annotations()

                # 4. ACT: Evaluate every action via SafetyGuard and execute sequentially
                mutated = False
                should_stop = False
                turn_blocked = False
                launch_failed_this_turn = False
                force_continue_after_open = False
                for idx, action in enumerate(actions):
                    if self._is_interrupted():
                        break

                    if action.type == ActionType.DONE:
                        _emit_turn_annotations()
                        if not launch_failed_this_turn:
                            should_stop = True
                        break
                    if action.type == ActionType.ASK_USER:
                        _emit_turn_annotations()
                        should_stop = True
                        break
                    if action.type == ActionType.CLEAR_ANNOTATIONS:
                        if self.callbacks.on_clear_annotations:
                            self.callbacks.on_clear_annotations()
                        continue
                    if action.type == ActionType.ZOOM_REGION:
                        _emit_turn_annotations()
                        if (
                            action.x is not None
                            and action.y is not None
                            and action.end_x is not None
                            and action.end_y is not None
                        ):
                            consecutive_zooms += 1
                            total_zooms += 1
                            if consecutive_zooms > 2 or total_zooms > 4:
                                self.screen.reset_zoom()
                                consecutive_zooms = 0
                                history.append(
                                    "Reset zoom to full desktop (zoom limit reached — if the target is not visible, explain to the user with status='needs_user')"
                                )
                                break
                            # Always resolve zoom_region against the full virtual desktop so a
                            # second zoom cleanly widens or re-aims instead of trapping inside a tiny crop
                            if self.screen.mapper.capture_region != self.screen.virtual_desktop:
                                self.screen.reset_zoom()
                            self.screen.set_zoom_region(action.x, action.y, action.end_x, action.end_y)
                            history.append(
                                f"Zoomed full-desktop region ({action.x:.0f},{action.y:.0f})-({action.end_x:.0f},{action.end_y:.0f})"
                            )
                            break  # Re-capture zoomed image immediately on next step
                        continue
                    if action.type == ActionType.RESET_ZOOM:
                        _emit_turn_annotations()
                        consecutive_zooms = 0
                        self.screen.reset_zoom()
                        history.append("Reset zoom to full desktop")
                        break
                    consecutive_zooms = 0

                    # Refresh foreground window, target window(s) beneath pointer coords, and UIA element name(s)
                    live_win = self._window_provider(include_uia=False)
                    target_win: WindowContext | None = None
                    extra_wins: list[WindowContext] = []
                    elem_names: list[str] = []
                    is_pointer_action = action.type in {
                        ActionType.CLICK,
                        ActionType.DOUBLE_CLICK,
                        ActionType.RIGHT_CLICK,
                        ActionType.DRAG,
                        ActionType.SCROLL,
                    }
                    if is_pointer_action and action.x is not None and action.y is not None:
                        tpx, tpy = mapper.norm_to_screen(action.x, action.y)
                        if self._point_window_provider is not None:
                            target_win = self._point_window_provider(tpx, tpy)
                        start_elem = self._resolve_target_element_name(window, target_win, tpx, tpy)
                        if start_elem:
                            elem_names.append(start_elem)

                    if (
                        action.type == ActionType.DRAG
                        and action.end_x is not None
                        and action.end_y is not None
                    ):
                        dpx, dpy = mapper.norm_to_screen(action.end_x, action.end_y)
                        drop_win: WindowContext | None = None
                        if self._point_window_provider is not None:
                            drop_win = self._point_window_provider(dpx, dpy)
                            extra_wins.append(drop_win)
                        drop_elem = self._resolve_target_element_name(window, drop_win, dpx, dpy)
                        if drop_elem and drop_elem not in elem_names:
                            elem_names.append(drop_elem)

                    target_element_name = " ".join(elem_names)
                    resolved_app: InstalledApp | None = None
                    if action.type == ActionType.OPEN_APP and self._app_resolver is not None:
                        try:
                            resolved_app = self._app_resolver(action.text)
                        except Exception:
                            resolved_app = None
                    decision = self.safety_guard.evaluate(
                        action,
                        live_win,
                        target_element_name=target_element_name,
                        target_window=target_win,
                        extra_windows=extra_wins or None,
                        resolved_app=resolved_app,
                    )

                    if decision.verdict == SafetyVerdict.BLOCK:
                        msg = f"Safety blocked: {decision.reason}"
                        self._emit_log(msg)
                        short_spoken = self._concise_block_speech(decision)
                        self._emit_speech(short_spoken)
                        last_speech = msg
                        pending_speech = ""
                        history.append(msg)
                        turn_blocked = True
                        should_stop = True
                        break

                    if decision.verdict == SafetyVerdict.CONFIRM:
                        _emit_turn_annotations()
                        # Pause override watch while user interacts with ConfirmationCard
                        self._set_ai_acting(False)
                        approved = self._request_user_confirmation(action, decision, mapper)
                        if self._abort_event.is_set() or self._override_event.is_set() or self._shutdown_event.is_set():
                            break
                        if not approved:
                            msg = f"User denied: {decision.requires_summary or decision.reason}"
                            self._emit_log(msg)
                            pending_speech = ""
                            history.append(msg)
                            should_stop = True
                            break

                        # ConfirmationCard called activateWindow(); restore foreground focus to the
                        # original target window before sending approved keyboard/foreground actions.
                        needs_focus_restore = action.type in {
                            ActionType.TYPE_TEXT,
                            ActionType.HOTKEY,
                        } or (
                            action.type == ActionType.SCROLL
                            and (action.x is None or action.y is None)
                        )
                        if (
                            needs_focus_restore
                            and live_win.hwnd > 0
                            and self._window_focus_restorer is not None
                            and not self._window_focus_restorer(live_win.hwnd)
                        ):
                            msg = (
                                f"Skipped approved {action.type.value}: could not restore focus "
                                f"to {live_win.title or live_win.process_name or 'target window'}."
                            )
                            self._emit_log(msg)
                            pending_speech = ""
                            history.append(msg)
                            should_stop = True
                            break

                        if self._mode == InteractionMode.ACT and not self._is_interrupted():
                            self._set_ai_acting(True)

                    # Action passed safety: draw turn annotations (if any) right before acting
                    _emit_turn_annotations()

                    # Execute the approved action with physical human-override continuously armed
                    if not self._set_running_state(SessionState.ACTING, f"Executing {action.type.value}"):
                        break
                    if self._mode == InteractionMode.ACT and not self._is_interrupted():
                        self._set_ai_acting(True)

                    has_more_actions = any(
                        a.type not in {ActionType.DONE, ActionType.ASK_USER, ActionType.CLEAR_ANNOTATIONS}
                        for a in actions[idx + 1 :]
                    )
                    if action.type == ActionType.OPEN_APP:
                        launch_res = self._app_launcher(
                            action.text, self.config.safety.block_terminals
                        )
                        if self._is_interrupted():
                            history.append(f"Interrupted during {self._summarize_action(action)}")
                            break
                        if not launch_res.launched:
                            consecutive_launch_failures += 1
                            launch_failed_this_turn = True
                            fail_msg = (
                                f"open_app({action.text!r}) failed: "
                                f"{launch_res.reason or 'app not found'}"
                            )
                            self._emit_log(fail_msg)
                            history.append(fail_msg)
                            continue
                        consecutive_launch_failures = 0
                        opened_name = launch_res.app_name or action.text
                        self._emit_log(f"Opened app: {opened_name}")
                        history.append(f"open_app({opened_name!r})")
                        mutated = True
                        already_focused = bool(
                            opened_name
                            and (
                                opened_name.lower() in live_win.title.lower()
                                or opened_name.lower().replace(" ", "")
                                in live_win.process_name.lower()
                            )
                        )
                        if already_focused:
                            self._interruptible_sleep(0.20)
                        else:
                            self._wait_for_foreground_change(
                                live_win.hwnd, max_wait_s=3.5, settle_after_s=0.35
                            )
                        if has_more_actions:
                            # Re-observe the newly opened window on the next step instead of executing
                            # stale-frame clicks or racing app startup with blind batched typing.
                            force_continue_after_open = True
                            break
                        continue

                    executed = self._execute_action(action, mapper)
                    if self._is_interrupted():
                        history.append(f"Interrupted during {self._summarize_action(action)}")
                        break
                    if not executed:
                        msg = f"Skipped unsupported or aborted action: {self._summarize_action(action)}"
                        self._emit_log(msg)
                        history.append(msg)
                        continue

                    mutated = True
                    history.append(self._summarize_action(action))

                    # Wait for OS shell / focus change before executing batched follow-up input
                    if has_more_actions and not self._is_interrupted():
                        clicked_other_window = (
                            action.type
                            in {
                                ActionType.CLICK,
                                ActionType.DOUBLE_CLICK,
                                ActionType.RIGHT_CLICK,
                            }
                            and target_win is not None
                            and (
                                (target_win.hwnd > 0 and target_win.hwnd != live_win.hwnd)
                                or target_win.process_name.strip().lower() == "explorer.exe"
                            )
                        )
                        if is_global_shell_hotkey(action) or clicked_other_window:
                            self._wait_for_foreground_change(
                                live_win.hwnd, max_wait_s=1.1, settle_after_s=0.08
                            )
                            continue

                    gap_s = self.config.control.action_gap_ms / 1000.0
                    if gap_s > 0 and not self._is_interrupted():
                        self._interruptible_sleep(gap_s)

                if (
                    pending_speech
                    and not turn_blocked
                    and not force_continue_after_open
                    and not self._is_interrupted()
                ):
                    last_speech = pending_speech
                    self._emit_speech(pending_speech)

                if self._redirect_event.is_set():
                    continue
                allow_retry_after_launch_fail = (
                    launch_failed_this_turn and consecutive_launch_failures <= 1 and not turn_blocked
                )
                if (
                    should_stop
                    or (
                        not allow_retry_after_launch_fail
                        and not force_continue_after_open
                        and (turn.status in {"done", "needs_user"} or not actions)
                    )
                ):
                    break

                # Wait briefly for desktop animations to settle before next vision turn
                if mutated and not self._is_interrupted():
                    self.screen.wait_for_settle(
                        min_wait_s=0.14, cancel_check=self._is_interrupted
                    )

            should_set_paused = False
            paused_detail = "Paused — user has control"
            should_set_idle = False
            idle_detail = "Ready"
            with self._state_lock:
                self._active_task = None
                if (
                    self._override_event.is_set()
                    and not self._abort_event.is_set()
                    and not self._shutdown_event.is_set()
                ):
                    if not self._resume_pending:
                        self._paused_task = _PausedTask(
                            goal=current_goal,
                            history=list(history),
                            step_offset=step_offset + steps_done,
                            source=source,
                        )
                        if self._state != SessionState.PAUSED_USER_OVERRIDE:
                            should_set_paused = True
                            if self._override_reason:
                                paused_detail = f"Paused: {self._override_reason}"
                elif self._abort_event.is_set() and not self._shutdown_event.is_set():
                    if self._state != SessionState.IDLE:
                        should_set_idle = True
                        idle_detail = "Stopped"
                elif not self._abort_event.is_set() and not self._shutdown_event.is_set():
                    self._record_session_memory_locked(
                        current_goal,
                        history,
                        speech=last_speech,
                    )
                    should_set_idle = True

            if should_set_paused:
                self._set_state(SessionState.PAUSED_USER_OVERRIDE, paused_detail)
            elif should_set_idle:
                self._set_state(SessionState.IDLE, idle_detail)
        finally:
            with self._state_lock:
                self._active_task = None
            self._set_ai_acting(False)

    def _request_user_confirmation(
        self, action: ActionSpec, decision: SafetyDecision, mapper: CoordinateMapper
    ) -> bool:
        sx, sy = (
            mapper.norm_to_screen(action.x, action.y)
            if (action.x is not None and action.y is not None)
            else (
                mapper.virtual_desktop.left + mapper.virtual_desktop.width // 2,
                mapper.virtual_desktop.top + mapper.virtual_desktop.height // 2,
            )
        )
        with self._state_lock:
            self._waiting_confirm = True
            self._confirm_approved = False
            self._confirm_event.clear()

        self._set_state(SessionState.WAITING_CONFIRMATION, decision.requires_summary or decision.reason)
        self._emit_speech(f"Confirm: {decision.requires_summary or decision.reason}")
        if self.callbacks.on_confirmation_request:
            self.callbacks.on_confirmation_request(
                ConfirmationRequest(action=action, decision=decision, screen_x=sx, screen_y=sy)
            )
        else:
            # Fail-safe: if no UI confirmation handler is attached, deny high-stakes actions!
            with self._state_lock:
                self._waiting_confirm = False
            return False

        # Wait up to 60s for user approval/denial (or abort)
        self._confirm_event.wait(timeout=60.0)
        with self._state_lock:
            approved = self._confirm_approved and not self._abort_event.is_set()
            self._waiting_confirm = False

        if self.callbacks.on_confirmation_closed:
            self.callbacks.on_confirmation_closed()
        return approved

    def _execute_action(self, action: ActionSpec, mapper: CoordinateMapper) -> bool:
        if action.type == ActionType.WAIT:
            self._interruptible_sleep(action.seconds)
            return True

        if action.type in {ActionType.CLICK, ActionType.DOUBLE_CLICK, ActionType.RIGHT_CLICK}:
            if action.x is None or action.y is None:
                return False
            px, py = mapper.norm_to_screen(action.x, action.y)
            if self.callbacks.on_annotations:
                self.callbacks.on_annotations(
                    [
                        AnnotationSpec(
                            kind=AnnotationKind.RIPPLE,
                            x=action.x,
                            y=action.y,
                            radius=22,
                            duration_ms=700,
                        )
                    ],
                    mapper,
                )
            clicks = 2 if action.type == ActionType.DOUBLE_CLICK else action.clicks
            button = "right" if action.type == ActionType.RIGHT_CLICK else action.button
            self.controller.click(px, py, mapper, button=button, clicks=clicks)
            return True

        if action.type == ActionType.MOVE:
            if action.x is not None and action.y is not None:
                px, py = mapper.norm_to_screen(action.x, action.y)
                self.controller.move_to(px, py, mapper, smooth=True)
                return True
            return False

        if action.type == ActionType.DRAG:
            if None not in (action.x, action.y, action.end_x, action.end_y):
                x1, y1 = mapper.norm_to_screen(action.x, action.y)  # type: ignore[arg-type]
                x2, y2 = mapper.norm_to_screen(action.end_x, action.end_y)  # type: ignore[arg-type]
                self.controller.drag(x1, y1, x2, y2, mapper, button=action.button)
                return True
            return False

        if action.type == ActionType.SCROLL:
            px = py = None
            if action.x is not None and action.y is not None:
                px, py = mapper.norm_to_screen(action.x, action.y)
            self.controller.scroll(px, py, mapper, delta_y=action.delta_y, delta_x=action.delta_x)
            return True

        if action.type == ActionType.TYPE_TEXT:
            self.controller.type_text(action.text, press_enter=action.press_enter)
            return True

        if action.type == ActionType.HOTKEY:
            try:
                res = self.controller.hotkey(action.keys)
            except ValueError as exc:
                self._emit_log(f"Unsupported hotkey ignored: {exc}")
                return False
            return res is not False

        return True

    @staticmethod
    def _summarize_action(action: ActionSpec) -> str:
        if action.type == ActionType.OPEN_APP:
            return f"open_app({action.text!r})"
        if action.type == ActionType.TYPE_TEXT:
            preview = action.text[:40] + ("..." if len(action.text) > 40 else "")
            return f"type_text({preview!r}, enter={action.press_enter})"
        if action.type == ActionType.HOTKEY:
            return f"hotkey({'+'.join(action.keys)})"
        if action.x is not None and action.y is not None:
            return f"{action.type.value}@({action.x:.0f},{action.y:.0f}) {action.target_description}"
        return action.type.value


class _CompositeCancelEvent(threading.Event):
    """Lightweight event view that reports set if ANY underlying cancellation event is set."""

    def __init__(self, *events: threading.Event) -> None:
        super().__init__()
        self._events = events

    def is_set(self) -> bool:
        return any(ev.is_set() for ev in self._events)
