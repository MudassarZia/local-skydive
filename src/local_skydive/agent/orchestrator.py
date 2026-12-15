"""Real-time reactive Skydive orchestrator tying vision, VLM, safety, overlay, voice, and OS input."""

from __future__ import annotations

import json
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
from local_skydive.control.win32_input import Win32Controller, get_cursor_position
from local_skydive.control.window_info import (
    UIA_CONTROL_TYPE_NAMES,
    get_focused_uia_control_type,
    get_foreground_window_context,
    get_uia_element_at_point,
    get_uia_element_name_at_point,
    get_window_context_at_point,
    is_current_process_elevated,
    probe_uia_elements_at_points,
    restore_foreground_window,
    yield_foreground_from_own_process,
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
from local_skydive.safety.guard import (
    PASSIVE_ACTION_TYPES,
    SafetyGuard,
    is_explicit_self_control_target,
    is_global_shell_hotkey,
)
from local_skydive.vision.annotations import refine_annotations
from local_skydive.vision.capture import ScreenStream, frame_diff_score
from local_skydive.vision.click_target import resolve_safe_click_target
from local_skydive.vision.coordinates import CoordinateMapper

CONFIRM_YES_WORDS = frozenset({"yes", "yeah", "yep", "approve", "approved", "confirm", "go", "go ahead", "ok", "okay", "do it", "proceed"})
CONFIRM_NO_WORDS = frozenset({"no", "nope", "deny", "denied", "cancel", "stop", "abort", "don't", "dont", "reject"})
RESUME_WORDS = frozenset({"resume", "continue", "keep going", "carry on", "go on", "resume task", "continue task"})
MAX_SESSION_MEMORY = 12
MOTION_NUDGE_STEPS = 2
MAX_CONTINUOUS_MOTION_STEPS = 4

# OS input action types that rely on Win32 SendInput (subject to UIPI on elevated windows)
_SEND_INPUT_ACTION_TYPES: frozenset[ActionType] = frozenset(
    {
        ActionType.CLICK,
        ActionType.DOUBLE_CLICK,
        ActionType.RIGHT_CLICK,
        ActionType.MOVE,
        ActionType.DRAG,
        ActionType.SCROLL,
        ActionType.TYPE_TEXT,
        ActionType.HOTKEY,
    }
)

_SPEECH_REQUEST_RE = re.compile(
    r"\?|\b(?:what(?:'s|s)?|how|why|who|when|which|tell\s+me|read\b|explain|describe|summarize|answer|say\b|speak\b|is\s+there|are\s+there|do\s+i|can\s+i)\b",
    re.IGNORECASE,
)

# Matches pure stop/cancel voice or text commands while a task is actively running (without a replacement command)
_STOP_COMMAND_RE = re.compile(
    r"^(?:(?:ok(?:ay)?|alright|all\s+right|hey|please|just|actually|no)\s*,?\s*)*"
    r"(?:"
    r"(?:stop|cancel|abort)(?:\s+(?:it|that|this|now|please|doing\s+(?:that|this)|moving(?:\s+(?:the\s+)?(?:cursor|mouse|it))?(?:\s+in\s+circles)?(?:\s+anymore)?))?"
    r"|never\s*mind"
    r"|(?:that'?s\s+)?enough(?:\s+for\s+now)?"
    r"|(?:do\s+not|don'?t)\s+(?:move|do|keep)(?:\s+(?:the\s+)?(?:cursor|mouse|it|that|this))?(?:\s+in\s+circles)?(?:\s+anymore)?"
    r")"
    r"(?:\s*,?\s*(?:please|thanks|thank\s+you|now|anymore))*[.!?]*$",
    re.IGNORECASE,
)


def is_stop_command(text: str) -> bool:
    """Return True if `text` is a standalone stop/cancel utterance (with no follow-up action)."""
    clean = " ".join((text or "").strip().split())
    if not clean:
        return False
    return bool(_STOP_COMMAND_RE.match(clean))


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


def _find_uia_element_info(
    ui_elements: list[dict[str, object]], px: int, py: int
) -> dict[str, object] | None:
    """Return the best matching UIA element dict containing or nearest to physical point (px, py)."""
    if not ui_elements:
        return None
    best_rect_el: dict[str, object] | None = None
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
                    best_rect_el = el
        else:
            no_rect_elements.append(el)
    if best_rect_el is not None:
        return best_rect_el

    # Only use center-point proximity fallback for elements lacking an explicit bounding rect,
    # so clicking near (but outside) a neighboring rect-bearing button never shadows ElementFromPoint.
    best_dist = 48.0
    best_el: dict[str, object] | None = None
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
            best_el = el
    return best_el


def _find_uia_element_name(ui_elements: list[dict[str, object]], px: int, py: int) -> str:
    """Return the best matching UIA element name containing or nearest to physical point (px, py)."""
    info = _find_uia_element_info(ui_elements, px, py)
    return str(info.get("name", "") or "").strip() if info else ""


def _action_signature(action: ActionSpec) -> tuple[object, ...] | None:
    """Coarse signature for detecting repeated stagnant mutating actions across steps."""
    if action.type in {
        ActionType.CLICK,
        ActionType.DOUBLE_CLICK,
        ActionType.RIGHT_CLICK,
    }:
        bx = round((action.x or 0.0) / 40.0)
        by = round((action.y or 0.0) / 40.0)
        return (action.type.value, bx, by, action.button)
    if action.type == ActionType.DRAG:
        return (
            "drag",
            round((action.x or 0.0) / 40.0),
            round((action.y or 0.0) / 40.0),
            round((action.end_x or 0.0) / 40.0),
            round((action.end_y or 0.0) / 40.0),
        )
    if action.type == ActionType.SCROLL:
        sy = 0 if action.delta_y == 0 else (1 if action.delta_y > 0 else -1)
        sx = 0 if action.delta_x == 0 else (1 if action.delta_x > 0 else -1)
        return ("scroll", sx, sy)
    if action.type == ActionType.HOTKEY:
        return ("hotkey", tuple(k.strip().lower() for k in action.keys))
    return None


@dataclass
class OrchestratorCallbacks:
    on_state_changed: Callable[[SessionState, str], None] | None = None
    on_annotations: Callable[[list[AnnotationSpec], CoordinateMapper], None] | None = None
    on_clear_annotations: Callable[[], None] | None = None
    on_speech: Callable[[str], None] | None = None
    on_log: Callable[[str], None] | None = None
    on_debug_log: Callable[[str], None] | None = None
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
        process_elevated_provider: Callable[[], bool] | None = None,
        focused_control_type_provider: Callable[[], int] | None = None,
        own_focus_yielder: Callable[[], bool] | None = None,
        hud_passthrough_handler: Callable[[bool], bool] | None = None,
        cursor_pos_provider: Callable[[], tuple[int, int]] | None = None,
    ) -> None:
        self.config = config
        self.screen = screen
        self.vlm = vlm
        self.callbacks = callbacks or OrchestratorCallbacks()
        self.safety_guard = safety_guard or SafetyGuard(config.safety)
        self._is_process_elevated = process_elevated_provider or is_current_process_elevated
        self._window_provider = window_provider or get_foreground_window_context
        self._focused_control_type_provider = focused_control_type_provider or (
            None if window_provider is not None else get_focused_uia_control_type
        )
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
        self._own_focus_yielder = own_focus_yielder or (
            None
            if window_provider is not None
            else (lambda: yield_foreground_from_own_process(own_pid=self.safety_guard.own_pid) > 0)
        )
        self._hud_passthrough_handler = hud_passthrough_handler
        self._cursor_pos_provider = cursor_pos_provider or (
            None if window_provider is not None else get_cursor_position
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
        self._active_overlay_notes: list[tuple[float | None, str]] = []
        self._agent_typed_hwnds: set[int] = set()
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
            self._active_overlay_notes.clear()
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

            # 3. If currently running a task, stop immediately on pure stop/cancel commands,
            #    otherwise live-redirect the active session!
            if self._state in {
                SessionState.SEEING,
                SessionState.THINKING,
                SessionState.ACTING,
            }:
                if is_stop_command(clean):
                    stop_reason = f"Stopped by {source} command: {clean}"
                else:
                    self._pending_redirect = clean
                    self._redirect_event.set()
                    self._emit_log(f"Live {source} redirect: {clean}")
                    return
            else:
                stop_reason = ""

        if stop_reason:
            self.stop_active_task(stop_reason)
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

    def stop_active_task(self, reason: str = "Stopped by user") -> None:
        """Stop the currently running task cleanly without wiping unrelated short-term session memory."""
        self._abort_event.set()
        with self._state_lock:
            self._pending_redirect = None
            self._paused_task = None
            self._resume_pending = False
            self._active_overlay_notes.clear()
            if self._waiting_confirm:
                self._confirm_approved = False
                self._confirm_event.set()
        self._set_ai_acting(False)
        self.screen.reset_zoom()
        if self.callbacks.on_confirmation_closed:
            self.callbacks.on_confirmation_closed()
        if self.callbacks.on_clear_annotations:
            self.callbacks.on_clear_annotations()
        self._set_state(SessionState.IDLE, reason)
        self._emit_log(reason)

    def abort_session(self, reason: str = "Aborted by user (Esc x2)") -> None:
        """Hard-stop the entire active session, cancel in-flight inference, and clear overlays & memory."""
        self._abort_event.set()
        self._override_event.set()
        with self._state_lock:
            self._pending_redirect = None
            self._paused_task = None
            self._resume_pending = False
            self._session_memory.clear()
            self._active_overlay_notes.clear()
            self._agent_typed_hwnds.clear()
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

    def _emit_debug(self, msg: str) -> None:
        if self.callbacks.on_debug_log:
            self.callbacks.on_debug_log(msg)

    def _snapshot_active_overlay_notes_locked(self) -> list[str]:
        """Prune expired timed annotations and return currently visible overlay descriptions."""
        now = time.monotonic()
        self._active_overlay_notes = [
            (exp, desc) for exp, desc in self._active_overlay_notes if exp is None or exp > now
        ]
        return [desc for _, desc in self._active_overlay_notes]

    def _emit_speech(self, text: str) -> None:
        clean = text.strip()
        if clean:
            dur_s = max(5.5, min(14.0, (3800 + len(clean) * 48) / 1000.0))
            expires_at = time.monotonic() + dur_s
            with self._state_lock:
                self._active_overlay_notes = [
                    (exp, n)
                    for exp, n in self._active_overlay_notes
                    if not n.startswith("screen_text ")
                ]
                self._active_overlay_notes.append((expires_at, f"screen_text {clean[:140]!r}"))
                if len(self._active_overlay_notes) > 12:
                    self._active_overlay_notes = self._active_overlay_notes[-12:]
            if self.callbacks.on_speech:
                self.callbacks.on_speech(clean)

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

    def _is_own_window(self, win: WindowContext | None) -> bool:
        return (
            win is not None
            and win.pid > 0
            and win.pid == self.safety_guard.own_pid
        )

    def _has_valid_external_window(self, win: WindowContext | None) -> bool:
        return (
            win is not None
            and (win.hwnd > 0 or win.pid > 0 or bool(win.process_name.strip()))
            and not self._is_own_window(win)
        )

    def _can_passthrough_hud(self, action: ActionSpec) -> bool:
        return (
            self._hud_passthrough_handler is not None
            and self._point_window_provider is not None
            and not is_explicit_self_control_target(action.target_description)
        )

    def _resolve_target_element_info(
        self,
        observed_window: WindowContext,
        target_window: WindowContext | None,
        px: int,
        py: int,
    ) -> dict[str, object] | None:
        """Resolve UIA element metadata at physical point (px, py) from live probe or cached tree."""
        if target_window is not None and (
            target_window.is_elevated or target_window.pid == self.safety_guard.own_pid
        ):
            return None
        same_window = target_window is None or target_window.hwnd in (0, observed_window.hwnd)
        if self._point_element_info_provider is not None:
            try:
                if self._point_element_info_provider is get_uia_element_at_point:
                    budget_ms = 45 if self.config.control.speed_mode == "fastest" else 65
                    probed = get_uia_element_at_point(px, py, timeout_ms=budget_ms)
                else:
                    probed = self._point_element_info_provider(px, py)
                if isinstance(probed, dict):
                    return probed
            except Exception:
                pass
        if same_window:
            cached = _find_uia_element_info(observed_window.ui_elements, px, py)
            if cached is not None:
                return cached
        if self._point_element_provider is not None:
            try:
                name = str(self._point_element_provider(px, py) or "").strip()
                if name:
                    return {"name": name, "type": 0}
            except Exception:
                return None
        return None

    def _resolve_target_element_name(
        self,
        observed_window: WindowContext,
        target_window: WindowContext | None,
        px: int,
        py: int,
    ) -> str:
        """Resolve UIA element name at physical point (px, py) from cached UIA tree or point probe."""
        info = self._resolve_target_element_info(observed_window, target_window, px, py)
        return str(info.get("name", "") or "").strip() if info else ""

    @staticmethod
    def _format_actions_debug(actions: Sequence[ActionSpec]) -> str:
        compact: list[dict[str, object]] = []
        for a in actions:
            item: dict[str, object] = {"type": a.type.value}
            if a.x is not None and a.y is not None:
                item["x"] = round(a.x, 1)
                item["y"] = round(a.y, 1)
            if a.end_x is not None and a.end_y is not None:
                item["end_x"] = round(a.end_x, 1)
                item["end_y"] = round(a.end_y, 1)
            if a.keys:
                item["keys"] = list(a.keys)
            if a.text:
                item["text"] = a.text[:60] + ("..." if len(a.text) > 60 else "")
            if a.delta_y or a.delta_x:
                item["delta"] = [a.delta_x, a.delta_y]
            if a.target_description:
                item["target"] = a.target_description[:80]
            if a.risk_hint != "low":
                item["risk"] = a.risk_hint
            compact.append(item)
        return json.dumps(compact, ensure_ascii=False)

    def _check_uipi_elevated_window(
        self,
        action: ActionSpec,
        live_win: WindowContext,
        target_win: WindowContext | None,
        extra_wins: Sequence[WindowContext],
    ) -> WindowContext | None:
        """Return an elevated WindowContext that will block Win32 SendInput via UIPI, or None."""
        if action.type not in _SEND_INPUT_ACTION_TYPES:
            return None
        if self._is_process_elevated():
            return None
        if target_win is not None and target_win.is_elevated:
            return target_win
        for win in extra_wins:
            if win.is_elevated:
                return win
        if live_win.is_elevated:
            # If pointer targets a non-elevated window while an elevated window holds foreground,
            # attempt to transfer foreground focus before concluding UIPI blocks SendInput.
            if (
                target_win is not None
                and not target_win.is_elevated
                and target_win.hwnd > 0
                and self._window_focus_restorer is not None
                and self._window_focus_restorer(target_win.hwnd)
            ):
                refreshed = self._window_provider(include_uia=False)
                if not refreshed.is_elevated:
                    return None
            return live_win
        return None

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
        root_goal = goal
        current_goal = goal
        redirected_from_goal: str | None = None
        consecutive_zooms = 0
        total_zooms = 0
        consecutive_launch_failures = 0
        consecutive_input_failures = 0
        consecutive_move_only_steps = 0
        stagnant_same_action = 0
        no_change_mutating_steps = 0
        prev_step_thumb = None
        prev_step_region = None
        prev_step_hwnd = 0
        prev_step_title = ""
        prev_step_sig: tuple[object, ...] | None = None
        last_step_mutated = False
        last_step_sig: tuple[object, ...] | None = None
        last_step_had_open_or_type = False
        prefetched_frame = None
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

                # Consume any live redirect feedback from voice/text and make it the active goal
                interjection: str | None = None
                if self._redirect_event.is_set():
                    with self._state_lock:
                        interjection = self._pending_redirect
                        self._pending_redirect = None
                        self._redirect_event.clear()
                    if interjection:
                        if interjection.strip().lower() != current_goal.strip().lower():
                            if current_goal.strip().lower() != root_goal.strip().lower():
                                redirected_from_goal = f"{root_goal[:140]} -> {current_goal[:140]}"
                            else:
                                redirected_from_goal = current_goal
                            history.append(
                                f"Previous goal ({current_goal!r}) superseded by user redirect: {interjection}"
                            )
                            current_goal = interjection
                            with self._state_lock:
                                if self._active_task is not None:
                                    self._active_task.goal = current_goal
                        else:
                            history.append(f"User redirected: {interjection}")
                        # Fresh user direction resets continuous-motion & stagnation counters
                        consecutive_move_only_steps = 0
                        stagnant_same_action = 0
                        no_change_mutating_steps = 0
                        consecutive_input_failures = 0
                        last_step_mutated = False
                        last_step_sig = None

                # 1. SEE: Grab fresh frame (or reuse settled frame) + run JPEG encode & UIA lookup in parallel!
                if not self._set_running_state(SessionState.SEEING, f"Step {global_step}: Observing desktop"):
                    break
                if (
                    prefetched_frame is not None
                    and prefetched_frame.region == self.screen.mapper.capture_region
                    and (time.monotonic() - prefetched_frame.timestamp) <= 0.25
                ):
                    frame = prefetched_frame
                else:
                    frame = self.screen.latest_frame(max_age_s=0.25)
                prefetched_frame = None
                mapper = CoordinateMapper(
                    virtual_desktop=frame.virtual_desktop,
                    capture_region=frame.region,
                )

                is_fastest = self.config.control.speed_mode == "fastest"
                send_max_w = min(self.config.vision.max_send_width, 1152) if is_fastest else self.config.vision.max_send_width
                send_max_h = min(self.config.vision.max_send_height, 648) if is_fastest else self.config.vision.max_send_height
                uia_budget_ms = min(self.config.vision.uia_timeout_ms, 50) if is_fastest else self.config.vision.uia_timeout_ms

                win_holder: list[WindowContext] = []
                win_err: list[Exception] = []

                def _fetch_window(
                    _inc: bool = self.config.vision.include_uia_elements,
                    _budget: int = uia_budget_ms,
                    _holder: list[WindowContext] = win_holder,
                    _err: list[Exception] = win_err,
                ) -> None:
                    try:
                        win = self._window_provider(include_uia=_inc, uia_timeout_ms=_budget)
                        if (
                            self._is_own_window(win)
                            and self._own_focus_yielder is not None
                        ):
                            try:
                                if self._own_focus_yielder():
                                    win = self._window_provider(
                                        include_uia=_inc, uia_timeout_ms=_budget
                                    )
                            except Exception:
                                pass
                        # Never leak Local Skydive's own HUD UIA elements into VLM prompts
                        if (
                            self._is_own_window(win)
                            and getattr(win, "ui_elements", None)
                            and hasattr(win, "model_copy")
                        ):
                            win = win.model_copy(update={"ui_elements": []})
                        _holder.append(win)
                    except Exception as exc:
                        _err.append(exc)

                win_thread = threading.Thread(target=_fetch_window, name="skydive-see-uia", daemon=True)
                win_thread.start()
                data_url, img_size = frame.encode_jpeg_base64(
                    max_width=send_max_w,
                    max_height=send_max_h,
                    quality=self.config.vision.jpeg_quality,
                )
                win_thread.join(timeout=max(0.5, uia_budget_ms / 1000.0 + 0.5))
                if win_err:
                    raise win_err[0]
                window = win_holder[0] if win_holder else WindowContext()

                if self._abort_event.is_set() or self._override_event.is_set() or self._shutdown_event.is_set():
                    break
                if self._redirect_event.is_set():
                    continue

                # Evaluate visual progress vs previous step to catch stagnant/unresponsive loops generally
                if prev_step_thumb is not None and prev_step_region == frame.region:
                    step_diff = frame_diff_score(prev_step_thumb, frame.thumbnail)
                else:
                    step_diff = 1.0
                same_window_as_prev = window.hwnd == prev_step_hwnd and window.title == prev_step_title
                if last_step_mutated:
                    if same_window_as_prev and step_diff < 0.006:
                        if last_step_sig is not None and last_step_sig == prev_step_sig:
                            stagnant_same_action += 1
                        else:
                            stagnant_same_action = 1 if last_step_sig is not None else 0
                        if step_diff < 0.003 and not last_step_had_open_or_type:
                            no_change_mutating_steps += 1
                    else:
                        stagnant_same_action = 0
                        no_change_mutating_steps = 0
                    prev_step_sig = last_step_sig
                prev_step_thumb = frame.thumbnail
                prev_step_region = frame.region
                prev_step_hwnd = window.hwnd
                prev_step_title = window.title
                last_step_mutated = False
                last_step_sig = None
                last_step_had_open_or_type = False

                if stagnant_same_action >= 4 or no_change_mutating_steps >= 6:
                    stop_msg = (
                        "Stopped repeating actions with no visible UI progress "
                        f"(same_action={stagnant_same_action}, no_change={no_change_mutating_steps})."
                    )
                    self._emit_log(stop_msg)
                    self._emit_debug(f"Step {global_step}: {stop_msg}")
                    spoken_stagnant = (
                        "The screen isn't responding to those actions, so I stopped retrying. "
                        "Let me know how you'd like to proceed."
                    )
                    self._emit_speech(spoken_stagnant)
                    last_speech = spoken_stagnant
                    history.append(stop_msg)
                    break
                if stagnant_same_action == 2 or no_change_mutating_steps == 3:
                    history.append(
                        "WARNING: Recent actions produced almost no visible UI change. "
                        "Do NOT repeat the exact same click/drag—try a different target area, "
                        "double_click, zoom_region, keyboard shortcut, or stop with status='needs_user'."
                    )

                uipi_active = bool(
                    self._mode == InteractionMode.ACT
                    and window.is_elevated
                    and not self._is_process_elevated()
                )

                # 2. THINK: Stream VLM plan with instant cancellation support
                if not self._set_running_state(
                    SessionState.THINKING,
                    f"Step {global_step}: Reasoning ({self.config.active_profile})",
                ):
                    break
                with self._state_lock:
                    overlay_notes_snapshot = self._snapshot_active_overlay_notes_locked()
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
                        previous_goal=redirected_from_goal,
                        uipi_blocked_active_window=uipi_active,
                        active_overlay_notes=overlay_notes_snapshot,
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
                self._emit_debug(
                    f"Step {global_step} goal={current_goal!r} "
                    f"win={window.title!r} proc={window.process_name!r} elevated={window.is_elevated} "
                    f"diff={step_diff:.4f} status={turn.status} anns={len(turn.annotations)} "
                    f"actions={self._format_actions_debug(turn.actions)}"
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
                    if not annotations_emitted and anns:
                        if self.callbacks.on_annotations:
                            self.callbacks.on_annotations(anns, cur_mapper)
                        annotations_emitted = True
                        non_ripple = [a for a in anns if a.kind != AnnotationKind.RIPPLE]
                        if non_ripple:
                            now_t = time.monotonic()
                            noted_entries: list[tuple[float | None, str]] = []
                            descs: list[str] = []
                            for a in non_ripple:
                                parts = [a.kind.value]
                                if a.text:
                                    parts.append(f"{a.text[:120]!r}")
                                if a.color:
                                    parts.append(f"color={a.color}")
                                if a.font_size:
                                    parts.append(f"size={a.font_size}")
                                parts.append(f"at ({a.x:.0f},{a.y:.0f})")
                                desc = " ".join(parts)
                                descs.append(desc)
                                exp = None if a.persistent else (now_t + a.duration_ms / 1000.0)
                                noted_entries.append((exp, desc))
                            with self._state_lock:
                                if any(a.replace for a in non_ripple):
                                    self._active_overlay_notes.clear()
                                self._active_overlay_notes.extend(noted_entries)
                                if len(self._active_overlay_notes) > 12:
                                    self._active_overlay_notes = self._active_overlay_notes[-12:]
                            history.append("Drew on screen: " + "; ".join(descs))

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
                # If the model already drew explicit on-screen TEXT (or a matching LABEL), avoid drawing duplicate text
                has_explicit_text_ann = any(
                    a.kind == AnnotationKind.TEXT and bool(a.text.strip())
                    for a in refined_annotations
                )
                if has_explicit_text_ann:
                    pending_speech = ""
                elif pending_speech:
                    pending_low = pending_speech.lower()
                    if any(
                        pending_low in a.text.strip().lower() or a.text.strip().lower() in pending_low
                        for a in refined_annotations
                        if a.kind == AnnotationKind.LABEL and a.text.strip()
                    ):
                        pending_speech = ""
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
                executed_types_this_step: set[ActionType] = set()
                step_sigs: list[tuple[object, ...]] = []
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
                        with self._state_lock:
                            self._active_overlay_notes.clear()
                        if self.callbacks.on_clear_annotations:
                            self.callbacks.on_clear_annotations()
                        history.append("Cleared screen annotations")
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

                    # Refresh foreground window, target window(s) beneath pointer coords, and UIA element metadata
                    live_win = self._window_provider(include_uia=False)
                    target_win: WindowContext | None = None
                    extra_wins: list[WindowContext] = []
                    elem_names: list[str] = []
                    target_control_type = 0
                    exec_point_override: tuple[int, int] | None = None
                    click_adjust_note = ""
                    use_hud_passthrough = False
                    is_pointer_action = action.type in {
                        ActionType.CLICK,
                        ActionType.DOUBLE_CLICK,
                        ActionType.RIGHT_CLICK,
                        ActionType.DRAG,
                        ActionType.SCROLL,
                    }

                    # If Local Skydive's own HUD still holds foreground focus (e.g. after user clicked
                    # Settings/Mic/Resume or dragged the HUD), yield focus back to the user's real app
                    # before evaluating foreground keyboard/scroll actions.
                    needs_foreground_target = (
                        action.type not in PASSIVE_ACTION_TYPES
                        and action.type != ActionType.OPEN_APP
                        and not is_global_shell_hotkey(action)
                        and not (is_pointer_action and action.x is not None and action.y is not None)
                    )
                    if (
                        needs_foreground_target
                        and self._is_own_window(live_win)
                        and self._own_focus_yielder is not None
                        and not is_explicit_self_control_target(action.target_description)
                    ):
                        try:
                            if self._own_focus_yielder():
                                live_win = self._window_provider(include_uia=False)
                        except Exception:
                            pass

                    if is_pointer_action and action.x is not None and action.y is not None:
                        tpx, tpy = mapper.norm_to_screen(action.x, action.y)
                        if self._point_window_provider is not None:
                            target_win = self._point_window_provider(tpx, tpy)

                        passthrough_probe_active = False
                        if self._is_own_window(target_win) and self._can_passthrough_hud(action):
                            assert self._hud_passthrough_handler is not None
                            assert self._point_window_provider is not None
                            if self._hud_passthrough_handler(True):
                                passthrough_probe_active = True
                                try:
                                    underlying_win = self._point_window_provider(tpx, tpy)
                                    if self._has_valid_external_window(underlying_win):
                                        target_win = underlying_win
                                        use_hud_passthrough = True
                                except Exception:
                                    pass

                        try:
                            start_info = self._resolve_target_element_info(window, target_win, tpx, tpy)
                            start_elem = str(start_info.get("name", "") or "").strip() if start_info else ""
                            target_control_type = int(start_info.get("type", 0) or 0) if start_info else 0

                            # General pre-click retargeting: avoid accidental row checkboxes/hover icons
                            # when the user/model intended to open the enclosing list/table/tree item.
                            if action.type in {ActionType.CLICK, ActionType.DOUBLE_CLICK}:
                                same_win_cache = (
                                    window.ui_elements
                                    if (target_win is None or target_win.hwnd in (0, window.hwnd))
                                    else ()
                                )
                                resolved_click = resolve_safe_click_target(
                                    tpx,
                                    tpy,
                                    target_description=action.target_description,
                                    goal=current_goal,
                                    element_info=start_info,
                                    ui_elements=same_win_cache,
                                    point_element_info_provider=self._point_element_info_provider,
                                    desktop=mapper.virtual_desktop,
                                )
                                if resolved_click.adjusted:
                                    exec_point_override = (resolved_click.px, resolved_click.py)
                                    tpx, tpy = resolved_click.px, resolved_click.py
                                    start_elem = resolved_click.element_name
                                    target_control_type = resolved_click.control_type
                                    if self._point_window_provider is not None:
                                        target_win = self._point_window_provider(tpx, tpy)
                                        if (
                                            not passthrough_probe_active
                                            and self._is_own_window(target_win)
                                            and self._can_passthrough_hud(action)
                                            and self._hud_passthrough_handler is not None
                                            and self._hud_passthrough_handler(True)
                                        ):
                                            passthrough_probe_active = True
                                            underlying_adj = self._point_window_provider(tpx, tpy)
                                            if self._has_valid_external_window(underlying_adj):
                                                target_win = underlying_adj
                                                use_hud_passthrough = True
                                                adj_info = self._resolve_target_element_info(
                                                    window, target_win, tpx, tpy
                                                )
                                                if adj_info:
                                                    start_elem = str(adj_info.get("name", "") or "").strip()
                                                    target_control_type = int(adj_info.get("type", 0) or 0)
                                        elif self._is_own_window(target_win):
                                            use_hud_passthrough = False
                                    orig_tag = UIA_CONTROL_TYPE_NAMES.get(
                                        resolved_click.original_control_type, "sub-control"
                                    )
                                    click_adjust_note = (
                                        f"adjusted from {orig_tag} {resolved_click.original_element_name!r} to row body"
                                    )
                                    self._emit_debug(f"Step {global_step}: {resolved_click.reason}")
                        finally:
                            if passthrough_probe_active and self._hud_passthrough_handler is not None:
                                self._hud_passthrough_handler(False)
                        if start_elem:
                            elem_names.append(start_elem)
                    elif (
                        action.type == ActionType.SCROLL
                        and (action.x is None or action.y is None)
                        and self._cursor_pos_provider is not None
                        and self._point_window_provider is not None
                    ):
                        try:
                            cpx, cpy = self._cursor_pos_provider()
                            cur_win = self._point_window_provider(cpx, cpy)
                            if self._is_own_window(cur_win):
                                resolved_under_cursor = False
                                if self._can_passthrough_hud(action):
                                    assert self._hud_passthrough_handler is not None
                                    if self._hud_passthrough_handler(True):
                                        try:
                                            underlying_cur = self._point_window_provider(cpx, cpy)
                                            if self._has_valid_external_window(underlying_cur):
                                                target_win = underlying_cur
                                                use_hud_passthrough = True
                                                resolved_under_cursor = True
                                        finally:
                                            self._hud_passthrough_handler(False)
                                if not resolved_under_cursor:
                                    target_win = cur_win
                            elif self._has_valid_external_window(cur_win):
                                target_win = cur_win
                        except Exception:
                            pass

                    if (
                        action.type == ActionType.DRAG
                        and action.end_x is not None
                        and action.end_y is not None
                    ):
                        dpx, dpy = mapper.norm_to_screen(action.end_x, action.end_y)
                        drop_win: WindowContext | None = None
                        drop_probe_active = False
                        if self._point_window_provider is not None:
                            drop_win = self._point_window_provider(dpx, dpy)
                            if self._is_own_window(drop_win) and self._can_passthrough_hud(action):
                                assert self._hud_passthrough_handler is not None
                                if self._hud_passthrough_handler(True):
                                    drop_probe_active = True
                                    try:
                                        underlying_drop = self._point_window_provider(dpx, dpy)
                                        if self._has_valid_external_window(underlying_drop):
                                            drop_win = underlying_drop
                                            use_hud_passthrough = True
                                    except Exception:
                                        pass
                        try:
                            if drop_win is not None:
                                extra_wins.append(drop_win)
                            drop_elem = self._resolve_target_element_name(window, drop_win, dpx, dpy)
                        finally:
                            if drop_probe_active and self._hud_passthrough_handler is not None:
                                self._hud_passthrough_handler(False)
                        if drop_elem and drop_elem not in elem_names:
                            elem_names.append(drop_elem)

                    target_element_name = " ".join(elem_names)
                    resolved_app: InstalledApp | None = None
                    if action.type == ActionType.OPEN_APP and self._app_resolver is not None:
                        try:
                            resolved_app = self._app_resolver(action.text)
                        except Exception:
                            resolved_app = None
                    focused_ctype = 0
                    if action.type == ActionType.HOTKEY and action.keys and self._focused_control_type_provider is not None:
                        keys_norm = {k.strip().lower().replace("-", "_").replace(" ", "_") for k in action.keys}
                        if keys_norm & {"delete", "del", "forward_delete"}:
                            try:
                                focused_ctype = int(self._focused_control_type_provider() or 0)
                            except Exception:
                                focused_ctype = 0
                    agent_typed_here = bool(live_win.hwnd > 0 and live_win.hwnd in self._agent_typed_hwnds)
                    decision = self.safety_guard.evaluate(
                        action,
                        live_win,
                        target_element_name=target_element_name,
                        target_window=target_win,
                        extra_windows=extra_wins or None,
                        resolved_app=resolved_app,
                        target_control_type=target_control_type,
                        focused_control_type=focused_ctype,
                        agent_typed_in_window=agent_typed_here,
                    )

                    self._emit_debug(
                        f"Step {global_step} act[{idx}]={action.type.value} "
                        f"target_win={(target_win.process_name if target_win else live_win.process_name)!r} "
                        f"elem_type={UIA_CONTROL_TYPE_NAMES.get(target_control_type, target_control_type)} "
                        f"elem={target_element_name[:60]!r} safety={decision.verdict.value}"
                        + (f"({decision.rule_id})" if decision.rule_id else "")
                        + (f" [{click_adjust_note}]" if click_adjust_note else "")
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

                    # Proactive Windows UIPI check for elevated non-security windows (e.g. Task Manager,
                    # Device Manager, elevated installers/IDEs) when Local Skydive runs non-elevated.
                    uipi_win = self._check_uipi_elevated_window(action, live_win, target_win, extra_wins)
                    if uipi_win is not None:
                        elev_name = uipi_win.title or uipi_win.process_name or "this elevated window"
                        uipi_log = (
                            f"Windows UIPI blocked {action.type.value} on elevated window "
                            f"{elev_name!r} ({uipi_win.process_name or 'unknown'}): "
                            "Local Skydive is running without Administrator privileges."
                        )
                        self._emit_log(uipi_log)
                        self._emit_debug(f"Step {global_step}: {uipi_log}")
                        uipi_spoken = (
                            f"I can't control {elev_name} because it's running as Administrator. "
                            "Switch to another window or relaunch Local Skydive as Administrator."
                        )
                        self._emit_speech(uipi_spoken)
                        last_speech = uipi_spoken
                        pending_speech = ""
                        history.append(uipi_log)
                        turn_blocked = True
                        should_stop = True
                        break

                    if decision.verdict == SafetyVerdict.CONFIRM:
                        _emit_turn_annotations()
                        # Pause override watch while user interacts with ConfirmationCard
                        self._set_ai_acting(False)
                        approved = self._request_user_confirmation(
                            action, decision, mapper, screen_point=exec_point_override
                        )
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
                        consecutive_input_failures = 0
                        opened_name = launch_res.app_name or action.text
                        self._emit_log(f"Opened app: {opened_name}")
                        history.append(f"open_app({opened_name!r})")
                        mutated = True
                        executed_types_this_step.add(ActionType.OPEN_APP)
                        last_step_had_open_or_type = True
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

                    if use_hud_passthrough:
                        if self._hud_passthrough_handler is None or not self._hud_passthrough_handler(True):
                            msg = "Safety blocked: could not pass pointer action safely through Skydive HUD."
                            self._emit_log(msg)
                            self._emit_speech("Blocked by safety: Skydive controls are protected.")
                            last_speech = msg
                            pending_speech = ""
                            history.append(msg)
                            turn_blocked = True
                            should_stop = True
                            break
                        try:
                            executed = self._execute_action(
                                action, mapper, override_point=exec_point_override
                            )
                            if executed and not self._is_interrupted():
                                time.sleep(0.015)
                        finally:
                            self._hud_passthrough_handler(False)
                    else:
                        executed = self._execute_action(
                            action, mapper, override_point=exec_point_override
                        )
                    if self._is_interrupted():
                        history.append(f"Interrupted during {self._summarize_action(action)}")
                        break
                    if not executed:
                        input_err = str(getattr(self.controller, "last_error", "") or "")
                        if input_err:
                            consecutive_input_failures += 1
                            fail_msg = f"OS input failed ({action.type.value}): {input_err}"
                            self._emit_log(fail_msg)
                            self._emit_debug(f"Step {global_step}: {fail_msg}")
                            history.append(fail_msg)
                            if consecutive_input_failures >= 2:
                                blocked_spoken = (
                                    "Windows blocked cursor or keyboard input on the active window. "
                                    "It may be running as Administrator or locking pointer input."
                                )
                                self._emit_speech(blocked_spoken)
                                last_speech = blocked_spoken
                                pending_speech = ""
                                turn_blocked = True
                                should_stop = True
                                break
                            continue
                        msg = f"Skipped unsupported or aborted action: {self._summarize_action(action)}"
                        self._emit_log(msg)
                        history.append(msg)
                        continue

                    consecutive_input_failures = 0
                    mutated = True
                    executed_types_this_step.add(action.type)
                    if action.type == ActionType.TYPE_TEXT:
                        last_step_had_open_or_type = True
                        if live_win.hwnd > 0 and live_win.process_name.strip().lower() != "explorer.exe":
                            self._agent_typed_hwnds.add(live_win.hwnd)
                    sig = _action_signature(action)
                    if sig is not None:
                        step_sigs.append(sig)

                    summary = self._summarize_action(action)
                    if click_adjust_note:
                        summary = f"{summary} [{click_adjust_note}]"
                    elif action.type in {ActionType.CLICK, ActionType.DOUBLE_CLICK} and target_element_name:
                        tag = UIA_CONTROL_TYPE_NAMES.get(target_control_type, "")
                        tag_prefix = f"{tag} " if tag else ""
                        summary = f"{summary} [hit {tag_prefix}{target_element_name[:42]!r}]"
                    history.append(summary)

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

                    gap_ms = (
                        min(5, self.config.control.action_gap_ms)
                        if is_fastest
                        else self.config.control.action_gap_ms
                    )
                    gap_s = gap_ms / 1000.0
                    if gap_s > 0 and has_more_actions and not self._is_interrupted():
                        self._interruptible_sleep(gap_s)

                # Update stagnation & finite continuous-motion trackers after step execution
                if mutated:
                    if executed_types_this_step and executed_types_this_step <= {
                        ActionType.MOVE,
                        ActionType.WAIT,
                    }:
                        if not should_stop and turn.status == "continue":
                            consecutive_move_only_steps += 1
                            if consecutive_move_only_steps >= MAX_CONTINUOUS_MOTION_STEPS:
                                done_motion_msg = (
                                    f"Auto-completed continuous pointer motion after "
                                    f"{consecutive_move_only_steps} steps."
                                )
                                self._emit_log(done_motion_msg)
                                self._emit_debug(f"Step {global_step}: {done_motion_msg}")
                                history.append(done_motion_msg)
                                should_stop = True
                            elif consecutive_move_only_steps == MOTION_NUDGE_STEPS:
                                history.append(
                                    "Note: You have already demonstrated cursor motion across several steps. "
                                    "Finish cleanly on the next step and set status='done' so the user "
                                    "does not have to tell you to stop."
                                )
                    else:
                        consecutive_move_only_steps = 0
                        last_step_mutated = True
                        last_step_sig = tuple(step_sigs) if step_sigs else None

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

                # Wait briefly for desktop UI to settle before next vision turn, tuned by action type & speed mode
                if mutated and not self._is_interrupted():
                    if executed_types_this_step <= {ActionType.MOVE, ActionType.WAIT, ActionType.CLEAR_ANNOTATIONS}:
                        pass  # Pure pointer motion needs zero post-step settle wait
                    elif executed_types_this_step <= {ActionType.TYPE_TEXT, ActionType.HOTKEY, ActionType.SCROLL}:
                        prefetched_frame = self.screen.wait_for_settle(
                            min_wait_s=0.015 if is_fastest else 0.035,
                            max_wait_s=0.10 if is_fastest else 0.22,
                            cancel_check=self._is_interrupted,
                        )
                    else:
                        prefetched_frame = self.screen.wait_for_settle(
                            min_wait_s=0.02 if is_fastest else 0.05,
                            max_wait_s=0.15 if is_fastest else 0.35,
                            cancel_check=self._is_interrupted,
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
        self,
        action: ActionSpec,
        decision: SafetyDecision,
        mapper: CoordinateMapper,
        *,
        screen_point: tuple[int, int] | None = None,
    ) -> bool:
        if screen_point is not None:
            sx, sy = screen_point
        elif action.x is not None and action.y is not None:
            sx, sy = mapper.norm_to_screen(action.x, action.y)
        else:
            sx = mapper.virtual_desktop.left + mapper.virtual_desktop.width // 2
            sy = mapper.virtual_desktop.top + mapper.virtual_desktop.height // 2
        with self._state_lock:
            self._waiting_confirm = True
            self._confirm_approved = False
            self._confirm_event.clear()

        self._set_state(SessionState.WAITING_CONFIRMATION, decision.requires_summary or decision.reason)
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

    def _execute_action(
        self,
        action: ActionSpec,
        mapper: CoordinateMapper,
        *,
        override_point: tuple[int, int] | None = None,
    ) -> bool:
        if action.type == ActionType.WAIT:
            self._interruptible_sleep(action.seconds)
            return True

        if action.type in {ActionType.CLICK, ActionType.DOUBLE_CLICK, ActionType.RIGHT_CLICK}:
            if override_point is not None:
                px, py = override_point
            elif action.x is not None and action.y is not None:
                px, py = mapper.norm_to_screen(action.x, action.y)
            else:
                return False
            clicks = 2 if action.type == ActionType.DOUBLE_CLICK else action.clicks
            button = "right" if action.type == ActionType.RIGHT_CLICK else action.button
            res = self.controller.click(px, py, mapper, button=button, clicks=clicks)
            if res is False or self._is_interrupted():
                return False
            # Draw click ripple only after cursor actually moved and click landed
            if self.callbacks.on_annotations:
                rnx, rny = mapper.screen_to_norm(px, py)
                self.callbacks.on_annotations(
                    [
                        AnnotationSpec(
                            kind=AnnotationKind.RIPPLE,
                            x=rnx,
                            y=rny,
                            radius=22,
                            duration_ms=700,
                        )
                    ],
                    mapper,
                )
            return True

        if action.type == ActionType.MOVE:
            if action.x is not None and action.y is not None:
                px, py = mapper.norm_to_screen(action.x, action.y)
                res = self.controller.move_to(px, py, mapper, smooth=True)
                return res is not False
            return False

        if action.type == ActionType.DRAG:
            if None not in (action.x, action.y, action.end_x, action.end_y):
                x1, y1 = mapper.norm_to_screen(action.x, action.y)  # type: ignore[arg-type]
                x2, y2 = mapper.norm_to_screen(action.end_x, action.end_y)  # type: ignore[arg-type]
                res = self.controller.drag(x1, y1, x2, y2, mapper, button=action.button)
                return res is not False
            return False

        if action.type == ActionType.SCROLL:
            px = py = None
            if action.x is not None and action.y is not None:
                px, py = mapper.norm_to_screen(action.x, action.y)
            res = self.controller.scroll(px, py, mapper, delta_y=action.delta_y, delta_x=action.delta_x)
            return res is not False

        if action.type == ActionType.TYPE_TEXT:
            res = self.controller.type_text(action.text, press_enter=action.press_enter)
            return res is not False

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
