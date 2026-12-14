"""Real-time reactive Skydive orchestrator tying vision, VLM, safety, overlay, voice, and OS input."""

from __future__ import annotations

import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from local_skydive.agent.parser import parse_agent_turn
from local_skydive.agent.prompts import build_observation_user_message, build_system_prompt
from local_skydive.backend.vlm_client import InferenceMetrics, VLMClient
from local_skydive.config import AppConfig
from local_skydive.control.win32_input import Win32Controller
from local_skydive.control.window_info import (
    get_foreground_window_context,
    get_window_context_at_point,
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
from local_skydive.safety.guard import SafetyGuard
from local_skydive.vision.capture import ScreenStream
from local_skydive.vision.coordinates import CoordinateMapper

CONFIRM_YES_WORDS = frozenset({"yes", "yeah", "yep", "approve", "approved", "confirm", "go", "go ahead", "ok", "okay", "do it", "proceed"})
CONFIRM_NO_WORDS = frozenset({"no", "nope", "deny", "denied", "cancel", "stop", "abort", "don't", "dont", "reject"})


@dataclass
class ConfirmationRequest:
    action: ActionSpec
    decision: SafetyDecision
    screen_x: int
    screen_y: int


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

        self._mode: InteractionMode = InteractionMode(config.initial_mode)
        self._state: SessionState = SessionState.IDLE
        self._state_lock = threading.RLock()

        # Cancellation / override controls
        self._abort_event = threading.Event()
        self._override_event = threading.Event()
        self._redirect_event = threading.Event()
        self._shutdown_event = threading.Event()

        # Pending inputs and interactive confirmation sync
        self._command_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self._pending_redirect: str | None = None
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

    def set_mode(self, mode: InteractionMode) -> None:
        self._mode = mode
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
        self._command_queue.put(("__shutdown__", "system"))
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=3.0)
        self._worker_thread = None

    def submit_user_input(self, text: str, source: str = "text") -> None:
        """Accept natural language input from either voice or text seamlessly at any time."""
        clean = text.strip()
        if not clean:
            return

        # 1. If waiting on a confirmation dialog, allow hands-free voice/text approval or denial!
        with self._state_lock:
            if self._waiting_confirm:
                low = clean.lower().strip(".!? ")
                if low in CONFIRM_YES_WORDS:
                    self.resolve_confirmation(True)
                    return
                if low in CONFIRM_NO_WORDS:
                    self.resolve_confirmation(False)
                    return

            # 2. If currently running a task, live-redirect the active session!
            if self._state in {
                SessionState.SEEING,
                SessionState.THINKING,
                SessionState.ACTING,
            }:
                self._pending_redirect = clean
                self._redirect_event.set()
                self._emit_log(f"Live {source} redirect: {clean}")
                return

        # 3. Otherwise start a new task immediately
        self._abort_event.clear()
        self._override_event.clear()
        self._redirect_event.clear()
        self._command_queue.put((clean, source))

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
            if self._state in {SessionState.IDLE, SessionState.PAUSED_USER_OVERRIDE}:
                return
            self._override_event.set()
            if self._waiting_confirm:
                self._confirm_approved = False
                self._confirm_event.set()
        self._set_ai_acting(False)
        self._set_state(SessionState.PAUSED_USER_OVERRIDE, f"Paused: {reason}")
        self._emit_log(f"Human override triggered: {reason}")

    def abort_session(self, reason: str = "Aborted by user (Esc x2)") -> None:
        """Hard-stop the entire active session, cancel in-flight inference, and clear overlays."""
        self._abort_event.set()
        self._override_event.set()
        with self._state_lock:
            self._pending_redirect = None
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

    def _is_interrupted(self) -> bool:
        return (
            self._abort_event.is_set()
            or self._override_event.is_set()
            or self._redirect_event.is_set()
            or self._shutdown_event.is_set()
        )

    def _set_state(self, state: SessionState, detail: str = "") -> None:
        with self._state_lock:
            self._state = state
        if self.callbacks.on_state_changed:
            self.callbacks.on_state_changed(state, detail)

    def _set_ai_acting(self, acting: bool) -> None:
        if self.callbacks.on_ai_acting_changed:
            self.callbacks.on_ai_acting_changed(acting)

    def _emit_log(self, msg: str) -> None:
        if self.callbacks.on_log:
            self.callbacks.on_log(msg)

    def _emit_speech(self, text: str) -> None:
        if text.strip() and self.callbacks.on_speech:
            self.callbacks.on_speech(text.strip())

    def _worker_loop(self) -> None:
        while not self._shutdown_event.is_set():
            try:
                goal, source = self._command_queue.get(timeout=0.25)
            except queue.Empty:
                continue
            if goal == "__shutdown__":
                break
            try:
                self.run_task(goal, source=source)
            except Exception as exc:
                self._set_ai_acting(False)
                self._set_state(SessionState.ERROR, str(exc))
                self._emit_log(f"Task error: {exc}")

    def run_task(self, goal: str, *, source: str = "text") -> None:
        """Run one complete reactive Skydive task loop synchronously (called on worker thread or in tests)."""
        self._abort_event.clear()
        self._override_event.clear()
        self._redirect_event.clear()
        self._pending_redirect = None
        self.screen.reset_zoom()

        history: list[str] = []
        current_goal = goal
        consecutive_zooms = 0
        total_zooms = 0
        self._emit_log(f"Started task ({source}, mode={self._mode.value}): {current_goal}")

        try:
            for step in range(1, self.config.max_steps_per_task + 1):
                if self._abort_event.is_set() or self._override_event.is_set() or self._shutdown_event.is_set():
                    break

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
                self._set_state(SessionState.SEEING, f"Step {step}: Observing desktop")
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

                # 2. THINK: Stream VLM plan with instant cancellation support
                self._set_state(SessionState.THINKING, f"Step {step}: Reasoning ({self.config.active_profile})")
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
                        step_index=step,
                        recent_history=history,
                        user_interjection=interjection,
                    ),
                ]
                cancel_ev = _CompositeCancelEvent(
                    self._abort_event, self._override_event, self._redirect_event, self._shutdown_event
                )
                vlm_res = self.vlm.complete_streaming(messages, cancel_event=cancel_ev)
                if self.callbacks.on_metrics:
                    self.callbacks.on_metrics(vlm_res.metrics)

                if vlm_res.cancelled:
                    if self._redirect_event.is_set():
                        # Loop immediately with the new redirect instruction!
                        continue
                    break

                turn = parse_agent_turn(vlm_res.content)
                self._emit_log(
                    f"Step {step} [{vlm_res.metrics.ttft_ms:.0f}ms TTFT, {vlm_res.metrics.tokens_per_sec:.1f} tok/s]: "
                    f"{turn.thought or turn.speech or '(no summary)'}"
                )

                # 3. ANNOTATE & SPEAK immediately
                if turn.annotations and self.callbacks.on_annotations:
                    self.callbacks.on_annotations(turn.annotations, mapper)
                if turn.speech:
                    self._emit_speech(turn.speech)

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

                # 4. ACT: Evaluate every action via SafetyGuard and execute sequentially
                mutated = False
                should_stop = False
                for action in actions:
                    if self._is_interrupted():
                        break

                    if action.type == ActionType.DONE:
                        should_stop = True
                        break
                    if action.type == ActionType.ASK_USER:
                        should_stop = True
                        break
                    if action.type == ActionType.CLEAR_ANNOTATIONS:
                        if self.callbacks.on_clear_annotations:
                            self.callbacks.on_clear_annotations()
                        continue
                    if action.type == ActionType.ZOOM_REGION:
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
                        consecutive_zooms = 0
                        self.screen.reset_zoom()
                        history.append("Reset zoom to full desktop")
                        break
                    consecutive_zooms = 0

                    # Refresh foreground window AND (for pointer actions) the actual window beneath target coords
                    live_win = self._window_provider(include_uia=False)
                    target_win: WindowContext | None = None
                    if (
                        self._point_window_provider is not None
                        and action.x is not None
                        and action.y is not None
                        and action.type
                        in {
                            ActionType.CLICK,
                            ActionType.DOUBLE_CLICK,
                            ActionType.RIGHT_CLICK,
                            ActionType.DRAG,
                            ActionType.SCROLL,
                        }
                    ):
                        tpx, tpy = mapper.norm_to_screen(action.x, action.y)
                        target_win = self._point_window_provider(tpx, tpy)
                    decision = self.safety_guard.evaluate(action, live_win, target_window=target_win)

                    if decision.verdict == SafetyVerdict.BLOCK:
                        msg = f"Safety blocked: {decision.reason}"
                        self._emit_log(msg)
                        self._emit_speech(msg)
                        history.append(msg)
                        should_stop = True
                        break

                    if decision.verdict == SafetyVerdict.CONFIRM:
                        approved = self._request_user_confirmation(action, decision, mapper)
                        if not approved:
                            msg = f"User denied: {decision.requires_summary or decision.reason}"
                            self._emit_log(msg)
                            history.append(msg)
                            should_stop = True
                            break

                    # Execute the approved action with physical human-override armed
                    self._set_state(SessionState.ACTING, f"Executing {action.type.value}")
                    self._set_ai_acting(True)
                    try:
                        self._execute_action(action, mapper)
                    finally:
                        self._set_ai_acting(False)

                    mutated = True
                    history.append(self._summarize_action(action))

                    gap_s = self.config.control.action_gap_ms / 1000.0
                    if gap_s > 0 and not self._is_interrupted():
                        time.sleep(gap_s)

                if self._redirect_event.is_set():
                    continue
                if should_stop or turn.status in {"done", "needs_user"} or not actions:
                    break

                # Wait briefly for desktop animations to settle before next vision turn
                if mutated and not self._is_interrupted():
                    self.screen.wait_for_settle(min_wait_s=0.14)

            if self._override_event.is_set() and not self._abort_event.is_set():
                self._set_state(SessionState.PAUSED_USER_OVERRIDE, "Paused — user has control")
            elif not self._abort_event.is_set():
                self._set_state(SessionState.IDLE, "Ready")
        finally:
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

    def _execute_action(self, action: ActionSpec, mapper: CoordinateMapper) -> None:
        if action.type == ActionType.WAIT:
            time.sleep(action.seconds)
            return

        if action.type in {ActionType.CLICK, ActionType.DOUBLE_CLICK, ActionType.RIGHT_CLICK}:
            if action.x is None or action.y is None:
                return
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
            return

        if action.type == ActionType.MOVE:
            if action.x is not None and action.y is not None:
                px, py = mapper.norm_to_screen(action.x, action.y)
                self.controller.move_to(px, py, mapper, smooth=True)
            return

        if action.type == ActionType.DRAG:
            if None not in (action.x, action.y, action.end_x, action.end_y):
                x1, y1 = mapper.norm_to_screen(action.x, action.y)  # type: ignore[arg-type]
                x2, y2 = mapper.norm_to_screen(action.end_x, action.end_y)  # type: ignore[arg-type]
                self.controller.drag(x1, y1, x2, y2, mapper, button=action.button)
            return

        if action.type == ActionType.SCROLL:
            px = py = None
            if action.x is not None and action.y is not None:
                px, py = mapper.norm_to_screen(action.x, action.y)
            self.controller.scroll(px, py, mapper, delta_y=action.delta_y, delta_x=action.delta_x)
            return

        if action.type == ActionType.TYPE_TEXT:
            self.controller.type_text(action.text, press_enter=action.press_enter)
            return

        if action.type == ActionType.HOTKEY:
            self.controller.hotkey(action.keys)
            return

    @staticmethod
    def _summarize_action(action: ActionSpec) -> str:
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
