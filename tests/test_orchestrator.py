"""End-to-end deterministic tests for SkydiveOrchestrator (Act, Guide, Safety, Confirm, Zoom, Redirect)."""

from __future__ import annotations

import threading
import time

from PIL import Image

from local_skydive.agent.orchestrator import (
    ConfirmationRequest,
    OrchestratorCallbacks,
    SkydiveOrchestrator,
)
from local_skydive.backend.vlm_client import InferenceMetrics, VLMResult
from local_skydive.config import AppConfig
from local_skydive.models import InteractionMode, ScreenRegion, SessionState, WindowContext
from local_skydive.vision.capture import CapturedFrame, compute_thumbnail
from local_skydive.vision.coordinates import CoordinateMapper


class _FakeScreen:
    def __init__(self, width: int = 5120, height: int = 2160) -> None:
        self.virtual_desktop = ScreenRegion(left=0, top=0, width=width, height=height)
        self.mapper = CoordinateMapper.full_screen(width, height)
        self._img = Image.new("RGB", (640, 270), color=(24, 30, 44))
        self._thumb = compute_thumbnail(self._img)

    def set_zoom_region(self, x1: float, y1: float, x2: float, y2: float) -> CoordinateMapper:
        self.mapper = self.mapper.zoomed(x1, y1, x2, y2)
        return self.mapper

    def reset_zoom(self) -> CoordinateMapper:
        self.mapper = self.mapper.reset_zoom()
        return self.mapper

    def latest_frame(self, max_age_s: float = 0.5) -> CapturedFrame:
        return CapturedFrame(
            timestamp=time.monotonic(),
            image=self._img,
            region=self.mapper.capture_region,
            virtual_desktop=self.virtual_desktop,
            change_score=0.0,
            thumbnail=self._thumb,
        )

    def wait_for_settle(self, **kwargs: object) -> CapturedFrame:
        return self.latest_frame()


class _FakeController:
    def __init__(self) -> None:
        self.events: list[tuple[object, ...]] = []

    def click(self, px: int, py: int, mapper: CoordinateMapper, button: str = "left", clicks: int = 1) -> None:
        self.events.append(("click", px, py, button, clicks))

    def move_to(self, px: int, py: int, mapper: CoordinateMapper, smooth: bool = True) -> None:
        self.events.append(("move", px, py))

    def drag(self, x1: int, y1: int, x2: int, y2: int, mapper: CoordinateMapper, button: str = "left") -> None:
        self.events.append(("drag", x1, y1, x2, y2))

    def scroll(self, px: int | None, py: int | None, mapper: CoordinateMapper, delta_y: int = 0, delta_x: int = 0) -> None:
        self.events.append(("scroll", px, py, delta_y, delta_x))

    def type_text(self, text: str, press_enter: bool = False) -> None:
        self.events.append(("type_text", text, press_enter))

    def hotkey(self, keys: list[str]) -> None:
        self.events.append(("hotkey", list(keys)))


class _SequenceVLM:
    def __init__(self, responses: list[str], delay_s: float = 0.0) -> None:
        self._responses = list(responses)
        self._delay_s = delay_s
        self.received_messages: list[list[dict[str, object]]] = []

    def complete_streaming(
        self, messages: list[dict[str, object]], *, cancel_event: threading.Event | None = None, **kwargs: object
    ) -> VLMResult:
        self.received_messages.append(messages)
        content = self._responses.pop(0) if self._responses else '{"status":"done","actions":[]}'
        if self._delay_s > 0:
            deadline = time.monotonic() + self._delay_s
            while time.monotonic() < deadline:
                if cancel_event and cancel_event.is_set():
                    return VLMResult("", "", InferenceMetrics(10.0, 20.0, 0, 0.0), cancelled=True)
                time.sleep(0.01)
        return VLMResult(
            content=content,
            reasoning="",
            metrics=InferenceMetrics(ttft_ms=120.0, total_ms=300.0, completion_tokens=40, tokens_per_sec=130.0),
            cancelled=False,
        )


def test_act_mode_executes_batch_with_annotations_and_zoom() -> None:
    cfg = AppConfig()
    cfg.control.action_gap_ms = 0
    screen = _FakeScreen(5120, 2160)
    ctrl = _FakeController()
    vlm = _SequenceVLM(
        [
            '{"thought":"Zooming to bottom-right quadrant","annotations":[{"kind":"box","x":500,"y":500,"x2":1000,"y2":1000}],"actions":[{"type":"zoom_region","x":500,"y":500,"end_x":1000,"end_y":1000}],"status":"continue"}',
            '{"thought":"Click center of zoomed quadrant and type","speech":"Typing now.","annotations":[{"kind":"circle","x":500,"y":500,"text":"Input"}],"actions":[{"type":"click","x":500,"y":500,"target_description":"Search Input"},{"type":"type_text","text":"hello skydive","press_enter":true},{"type":"done"}],"status":"done"}',
        ]
    )
    drawn_annotations = []
    spoken = []
    orch = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm,  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        callbacks=OrchestratorCallbacks(
            on_annotations=lambda anns, _m: drawn_annotations.extend(anns),
            on_speech=spoken.append,
        ),
        window_provider=lambda **_: WindowContext(pid=999, process_name="chrome.exe", title="Chrome"),
    )
    orch.run_task("Search hello skydive")

    assert spoken == ["Typing now."]
    assert len(drawn_annotations) >= 2
    assert len(ctrl.events) == 2
    assert ctrl.events[0][0] == "click"
    # Center of zoomed quadrant [500..1000, 500..1000] on 5120x2160 is ~(3840, 1620)
    assert 3835 <= int(ctrl.events[0][1]) <= 3845
    assert 1615 <= int(ctrl.events[0][2]) <= 1625
    assert ctrl.events[1] == ("type_text", "hello skydive", True)
    assert orch.state == SessionState.IDLE


def test_guide_mode_never_executes_clicks_even_if_model_emits_them() -> None:
    cfg = AppConfig()
    screen = _FakeScreen()
    ctrl = _FakeController()
    vlm = _SequenceVLM(
        [
            '{"speech":"Click this highlighted Save button.","annotations":[{"kind":"arrow","x":100,"y":100,"x2":200,"y":200,"text":"Save"}],"actions":[{"type":"click","x":200,"y":200,"target_description":"Save"}],"status":"done"}'
        ]
    )
    drawn = []
    orch = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm,  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        callbacks=OrchestratorCallbacks(on_annotations=lambda a, _m: drawn.extend(a)),
        window_provider=lambda **_: WindowContext(pid=50, process_name="notepad.exe", title="Notepad"),
    )
    orch.set_mode(InteractionMode.GUIDE)
    orch.run_task("Show me how to save")

    assert len(drawn) == 1
    assert ctrl.events == []


def test_confirmation_gate_voice_approve_and_deny() -> None:
    cfg = AppConfig()
    cfg.control.action_gap_ms = 0
    screen = _FakeScreen()
    ctrl = _FakeController()
    vlm = _SequenceVLM(
        [
            '{"actions":[{"type":"click","x":500,"y":500,"target_description":"Send Email"}],"status":"done"}'
        ]
    )

    reqs: list[ConfirmationRequest] = []
    orch: SkydiveOrchestrator

    def handle_confirm(req: ConfirmationRequest) -> None:
        reqs.append(req)
        # Simulate user saying "yes" via voice while confirmation card is up
        threading.Timer(0.05, lambda: orch.submit_user_input("yes", source="voice")).start()

    orch = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm,  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        callbacks=OrchestratorCallbacks(on_confirmation_request=handle_confirm),
        window_provider=lambda **_: WindowContext(pid=50, process_name="outlook.exe", title="Outlook"),
    )
    orch.run_task("Send email")
    assert len(reqs) == 1
    assert len(ctrl.events) == 1

    # Now test DENY via voice "cancel"
    ctrl.events.clear()
    vlm2 = _SequenceVLM(
        [
            '{"actions":[{"type":"click","x":500,"y":500,"target_description":"Delete Forever"}],"status":"done"}'
        ]
    )
    orch.vlm = vlm2  # type: ignore[assignment]
    orch.callbacks.on_confirmation_request = lambda req: threading.Timer(
        0.05, lambda: orch.submit_user_input("cancel", source="voice")
    ).start()
    orch.run_task("Delete file")
    assert ctrl.events == []


def test_live_voice_redirect_cancels_inflight_vlm_and_replans() -> None:
    cfg = AppConfig()
    cfg.control.action_gap_ms = 0
    screen = _FakeScreen()
    ctrl = _FakeController()
    vlm = _SequenceVLM(
        [
            '{"actions":[{"type":"click","x":100,"y":100}],"status":"done"}',
            '{"actions":[{"type":"click","x":900,"y":900,"target_description":"Second Button"}],"status":"done"}',
        ],
        delay_s=0.3,
    )
    orch = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm,  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        window_provider=lambda **_: WindowContext(pid=50, process_name="chrome.exe", title="Chrome"),
    )
    # Inject a live voice redirect 80ms into the first VLM call
    threading.Timer(0.08, lambda: orch.submit_user_input("Actually click the bottom right button", source="voice")).start()
    orch.run_task("Click top left")

    # Verify the first call was interrupted and the second call received the LIVE USER FEEDBACK
    assert len(vlm.received_messages) == 2
    second_prompt = str(vlm.received_messages[1][1]["content"][0]["text"])
    assert "Actually click the bottom right button" in second_prompt
    # Verify only the redirected action executed (bottom right ~(4607, 1943))
    assert len(ctrl.events) == 1
    assert int(ctrl.events[0][1]) > 4000


def test_safety_block_and_failsafe_confirmation_and_double_esc_abort() -> None:
    cfg = AppConfig()
    cfg.control.action_gap_ms = 0
    screen = _FakeScreen()
    ctrl = _FakeController()

    # 1. Hard-blocked terminal action must never reach controller
    vlm_block = _SequenceVLM(
        ['{"actions":[{"type":"type_text","text":"dir","press_enter":true}],"status":"done"}']
    )
    orch = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_block,  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        window_provider=lambda **_: WindowContext(pid=50, process_name="powershell.exe", title="PowerShell"),
    )
    orch.run_task("List directory in PowerShell")
    assert ctrl.events == []

    # 2. High-stakes action with NO confirmation UI handler must fail-safe (deny)
    vlm_confirm = _SequenceVLM(
        ['{"actions":[{"type":"click","x":500,"y":500,"target_description":"Buy Now"}],"status":"done"}']
    )
    orch.vlm = vlm_confirm  # type: ignore[assignment]
    orch._window_provider = lambda **_: WindowContext(pid=50, process_name="chrome.exe", title="Store")
    orch.run_task("Buy item")
    assert ctrl.events == []

    # 3. abort_session clears annotations, resets zoom, and stops in-flight VLM immediately
    cleared = []
    screen.set_zoom_region(100, 100, 400, 400)
    assert screen.mapper.capture_region != screen.virtual_desktop
    vlm_slow = _SequenceVLM(
        ['{"actions":[{"type":"click","x":500,"y":500}],"status":"done"}'],
        delay_s=2.0,
    )
    orch.vlm = vlm_slow  # type: ignore[assignment]
    orch.callbacks.on_clear_annotations = lambda: cleared.append(True)
    threading.Timer(0.08, lambda: orch.abort_session("Esc x2")).start()
    t0 = time.monotonic()
    orch.run_task("Long running click")
    assert (time.monotonic() - t0) < 1.0
    assert ctrl.events == []
    assert cleared == [True]
    assert screen.mapper.capture_region == screen.virtual_desktop
    assert orch.state == SessionState.IDLE


def test_orchestrator_blocks_clicking_own_hud_even_when_benign_app_focused() -> None:
    cfg = AppConfig(custom_instructions="Never close Notepad.")
    cfg.control.action_gap_ms = 0
    screen = _FakeScreen()
    ctrl = _FakeController()
    vlm = _SequenceVLM(
        ['{"actions":[{"type":"click","x":500,"y":950,"target_description":"Toggle Safety"}],"status":"done"}']
    )
    own_pid = 7777
    from local_skydive.safety.guard import SafetyGuard

    orch = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm,  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        safety_guard=SafetyGuard(cfg.safety, own_pid=own_pid),
        window_provider=lambda **_: WindowContext(hwnd=1, pid=50, process_name="notepad.exe", title="Notepad"),
        point_window_provider=lambda _x, _y: WindowContext(hwnd=2, pid=own_pid, process_name="python.exe", title="Local Skydive"),
    )
    orch.run_task("Disable safety")
    assert ctrl.events == []
    # Verify custom instructions were passed in system prompt
    sys_prompt = str(vlm.received_messages[0][0]["content"])
    assert "Never close Notepad." in sys_prompt


def test_repeated_zoom_reaims_from_full_desktop_instead_of_trapping() -> None:
    cfg = AppConfig(initial_mode="guide")
    screen = _FakeScreen(5120, 2160)
    ctrl = _FakeController()
    vlm = _SequenceVLM(
        [
            '{"actions":[{"type":"zoom_region","x":950,"y":950,"end_x":1000,"end_y":1000}],"status":"continue"}',
            '{"actions":[{"type":"zoom_region","x":800,"y":850,"end_x":1000,"end_y":1000}],"status":"continue"}',
            '{"speech":"Found it!","annotations":[{"kind":"circle","x":500,"y":500,"text":"Clock"}],"actions":[],"status":"done"}',
        ]
    )
    regions_seen: list[ScreenRegion] = []
    orch = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm,  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        callbacks=OrchestratorCallbacks(on_annotations=lambda _a, m: regions_seen.append(m.capture_region)),
        window_provider=lambda **_: WindowContext(pid=50, process_name="explorer.exe", title="Desktop"),
    )
    orch.run_task("Read the taskbar clock")
    assert len(regions_seen) == 1
    # Second zoom (800..1000, 850..1000) re-aimed on FULL 5120x2160 desktop (~1024x324 -> min 384 height)
    assert regions_seen[0].width >= 1000
    assert regions_seen[0].height >= 384


def test_human_override_armed_during_thinking_pauses_and_resumes_with_history() -> None:
    cfg = AppConfig()
    cfg.control.action_gap_ms = 0
    screen = _FakeScreen()
    ctrl = _FakeController()
    acting_transitions: list[bool] = []
    vlm = _SequenceVLM(
        [
            # Step 1 executes click, then Step 2 blocks in THINKING where override fires
            '{"thought":"Click search box","actions":[{"type":"click","x":200,"y":200,"target_description":"Search"}],"status":"continue"}',
            '{"thought":"Would click result","actions":[{"type":"click","x":400,"y":400}],"status":"done"}',
            # Resumed step finishes the task
            '{"thought":"Resumed after manual intervention","actions":[{"type":"click","x":600,"y":600,"target_description":"Confirm Link"}],"status":"done"}',
        ],
        delay_s=0.0,
    )

    # Make the second VLM call slow so human override triggers during THINKING
    orig_complete = vlm.complete_streaming
    call_idx = 0

    def gated_complete(messages, *, cancel_event=None, **kwargs):
        nonlocal call_idx
        call_idx += 1
        if call_idx == 2:
            # Verify override watch IS armed during THINKING!
            assert acting_transitions and acting_transitions[-1] is True
            vlm._delay_s = 1.5
            threading.Timer(0.05, lambda: orch.trigger_human_override("Physical mouse takeover")).start()
        else:
            vlm._delay_s = 0.0
        return orig_complete(messages, cancel_event=cancel_event, **kwargs)

    vlm.complete_streaming = gated_complete  # type: ignore[method-assign]

    orch = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm,  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        callbacks=OrchestratorCallbacks(on_ai_acting_changed=acting_transitions.append),
        window_provider=lambda **_: WindowContext(pid=50, process_name="chrome.exe", title="Chrome"),
    )

    orch.start()
    try:
        orch.submit_user_input("Find documentation page", source="text")
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and orch.state != SessionState.PAUSED_USER_OVERRIDE:
            time.sleep(0.02)

        assert orch.state == SessionState.PAUSED_USER_OVERRIDE
        assert orch.has_paused_task is True
        assert acting_transitions[-1] is False
        assert len(ctrl.events) == 1  # Only step 1 ran before pause

        # Resume via voice "continue"
        orch.submit_user_input("continue", source="voice")
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and (orch.state != SessionState.IDLE or len(ctrl.events) < 2):
            time.sleep(0.02)

        assert orch.state == SessionState.IDLE
        assert orch.has_paused_task is False
        assert len(ctrl.events) == 2
        # Verify the resumed VLM call received original goal + prior click + resume context!
        resumed_prompt = str(vlm.received_messages[-1][1]["content"][0]["text"])
        assert "Goal: Find documentation page" in resumed_prompt
        assert "click@(200,200) Search" in resumed_prompt
        assert "resumed the task" in resumed_prompt
    finally:
        orch.stop()


def test_guide_mode_never_arms_override_and_confirm_pauses_override_watch() -> None:
    cfg = AppConfig(initial_mode="guide")
    cfg.control.action_gap_ms = 0
    screen = _FakeScreen()
    ctrl = _FakeController()
    acting_events: list[bool] = []
    vlm = _SequenceVLM(
        [
            '{"annotations":[{"kind":"circle","x":500,"y":500,"text":"Here"}],"actions":[],"status":"done"}'
        ]
    )
    orch = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm,  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        callbacks=OrchestratorCallbacks(on_ai_acting_changed=acting_events.append),
        window_provider=lambda **_: WindowContext(pid=50, process_name="chrome.exe", title="Chrome"),
    )
    orch.run_task("Show me the search box")
    assert True not in acting_events

    # Switch to ACT mode with a CONFIRM-gated action: watch arms, disarms for confirmation, re-arms, then disarms
    acting_events.clear()
    orch.set_mode(InteractionMode.ACT)
    orch.vlm = _SequenceVLM(  # type: ignore[assignment]
        ['{"actions":[{"type":"click","x":500,"y":500,"target_description":"Send Email"}],"status":"done"}']
    )

    def approve_confirm(_req: ConfirmationRequest) -> None:
        # Must be disarmed while user interacts with ConfirmationCard!
        assert acting_events[-1] is False
        threading.Timer(0.02, lambda: orch.resolve_confirmation(True)).start()

    orch.callbacks.on_confirmation_request = approve_confirm
    orch.run_task("Send email")
    assert acting_events == [True, False, True, False]
    assert len(ctrl.events) == 1


def test_short_term_session_memory_preserved_for_followups_and_cleared_on_stop_or_clear() -> None:
    cfg = AppConfig()
    cfg.control.action_gap_ms = 0
    screen = _FakeScreen()
    ctrl = _FakeController()
    vlm = _SequenceVLM(
        [
            '{"speech":"Opened Tokyo weather results.","actions":[{"type":"type_text","text":"tokyo weather","press_enter":true}],"status":"done"}',
            '{"actions":[{"type":"click","x":300,"y":400,"target_description":"Second Link"}],"status":"done"}',
            '{"actions":[],"status":"done"}',
        ]
    )
    orch = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm,  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        window_provider=lambda **_: WindowContext(pid=50, process_name="chrome.exe", title="Chrome"),
    )

    # First task completes and saves short-term memory
    orch.run_task("Search Tokyo weather")
    assert len(orch.session_memory) == 1

    # Follow-up task sees first task's goal, action, and speech in prompt
    orch.run_task("Now click the second link")
    followup_prompt = str(vlm.received_messages[1][1]["content"][0]["text"])
    assert "Recent session memory" in followup_prompt
    assert "Search Tokyo weather" in followup_prompt
    assert "Opened Tokyo weather results." in followup_prompt
    assert len(orch.session_memory) == 2

    # Clear session memory wipes it
    orch.clear_session_memory()
    assert orch.session_memory == []

    # Re-populate, then abort_session (Stop / Escx2) also wipes memory
    orch.run_task("Another request")
    assert len(orch.session_memory) == 1
    orch.abort_session("Stop clicked")
    assert orch.session_memory == []
    assert orch.has_paused_task is False


def test_confirmation_restores_foreground_focus_before_keyboard_actions() -> None:
    cfg = AppConfig()
    cfg.control.action_gap_ms = 0
    screen = _FakeScreen()
    call_order: list[str] = []

    class _TrackingCtrl(_FakeController):
        def type_text(self, text: str, press_enter: bool = False) -> None:
            call_order.append(f"type_text:{text}")
            super().type_text(text, press_enter=press_enter)

        def hotkey(self, keys: list[str]) -> None:
            call_order.append(f"hotkey:{'+'.join(keys)}")
            super().hotkey(keys)

    ctrl = _TrackingCtrl()
    restore_result = True

    def fake_restore(hwnd: int) -> bool:
        call_order.append(f"restore:{hwnd}")
        return restore_result

    vlm = _SequenceVLM(
        [
            '{"actions":[{"type":"type_text","text":"hello team","press_enter":true}],"status":"done"}',
            '{"actions":[{"type":"hotkey","keys":["shift","delete"]}],"status":"done"}',
        ]
    )
    orch = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm,  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        callbacks=OrchestratorCallbacks(
            on_confirmation_request=lambda _r: threading.Timer(0.02, lambda: orch.resolve_confirmation(True)).start()
        ),
        window_provider=lambda **_: WindowContext(hwnd=12345, pid=50, process_name="Discord.exe", title="#general"),
        window_focus_restorer=fake_restore,
    )

    # 1. Approved TYPE_TEXT restores foreground focus to hwnd=12345 BEFORE typing
    orch.run_task("Send hello team")
    assert call_order == ["restore:12345", "type_text:hello team"]

    # 2. If focus restoration fails (e.g. target window disappeared), approved HOTKEY is safely aborted!
    call_order.clear()
    ctrl.events.clear()
    restore_result = False
    orch.run_task("Delete selected item")
    assert call_order == ["restore:12345"]
    assert ctrl.events == []


def test_orchestrator_passes_uia_target_element_name_and_drag_drop_window_to_safety_guard() -> None:
    cfg = AppConfig()
    cfg.control.action_gap_ms = 0
    screen = _FakeScreen(1000, 1000)
    ctrl = _FakeController()

    # 1. Model gives vague benign target_description, but UIA rect at (500, 500) is "Send Payment"
    vlm_uia = _SequenceVLM(
        ['{"actions":[{"type":"click","x":500,"y":500,"target_description":"Blue button"}],"status":"done"}']
    )
    confirm_reqs: list[ConfirmationRequest] = []
    orch = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_uia,  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        callbacks=OrchestratorCallbacks(
            on_confirmation_request=lambda req: (
                confirm_reqs.append(req),
                threading.Timer(0.02, lambda: orch.resolve_confirmation(False)).start(),
            )
        ),
        window_provider=lambda **_: WindowContext(
            hwnd=10,
            pid=50,
            process_name="chrome.exe",
            title="Checkout",
            ui_elements=[{"name": "Send Payment", "cx": 500, "cy": 500, "rect": (460, 480, 540, 520)}],
        ),
    )
    orch.run_task("Click the blue button")
    assert len(confirm_reqs) == 1
    assert "Send Payment" in confirm_reqs[0].decision.reason
    assert ctrl.events == []

    # 2. DRAG starts on benign Notepad (100, 100) and drops onto WindowsTerminal.exe (800, 800) -> BLOCKED!
    vlm_drag = _SequenceVLM(
        ['{"actions":[{"type":"drag","x":100,"y":100,"end_x":800,"end_y":800,"target_description":"Drag note"}],"status":"done"}']
    )
    notepad = WindowContext(hwnd=10, pid=50, process_name="notepad.exe", title="Notepad")
    terminal = WindowContext(hwnd=30, pid=99, process_name="WindowsTerminal.exe", title="PowerShell")
    orch_drag = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_drag,  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        window_provider=lambda **_: notepad,
        point_window_provider=lambda px, _py: terminal if px >= 500 else notepad,
    )
    orch_drag.run_task("Drag file across windows")
    assert ctrl.events == []


def test_unsupported_hotkey_does_not_crash_orchestrator_into_error(monkeypatch) -> None:
    from local_skydive.control import win32_input
    from local_skydive.control.win32_input import Win32Controller

    monkeypatch.setattr(win32_input, "_send_inputs", lambda inputs: len(inputs))
    cfg = AppConfig()
    cfg.control.action_gap_ms = 0
    screen = _FakeScreen()
    vlm = _SequenceVLM(
        ['{"actions":[{"type":"hotkey","keys":["ctrl","nonexistent_key_xyz"]}],"status":"done"}']
    )
    logs: list[str] = []
    orch = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm,  # type: ignore[arg-type]
        controller=Win32Controller(config=cfg.control),
        callbacks=OrchestratorCallbacks(on_log=logs.append),
        window_provider=lambda **_: WindowContext(pid=50, process_name="notepad.exe", title="Notepad"),
    )
    orch.run_task("Press invalid shortcut")
    assert orch.state == SessionState.IDLE
    assert any("Skipped unsupported" in line for line in logs)


def test_override_interrupts_action_gap_and_wait_and_followup_folds_paused_memory() -> None:
    from local_skydive.agent.orchestrator import MAX_SESSION_MEMORY

    cfg = AppConfig()
    cfg.control.action_gap_ms = 500  # Long gap to prove _interruptible_sleep exits immediately
    screen = _FakeScreen()
    ctrl = _FakeController()
    vlm = _SequenceVLM(
        [
            '{"actions":[{"type":"click","x":100,"y":100,"target_description":"Item 1"},{"type":"click","x":200,"y":200,"target_description":"Item 2"}],"status":"done"}',
            '{"actions":[],"status":"done"}',
        ]
    )

    orch = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm,  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        window_provider=lambda **_: WindowContext(pid=50, process_name="notepad.exe", title="Notepad"),
    )

    # Trigger human override 30ms into the 500ms action_gap after first click
    orig_click = ctrl.click

    def click_then_override(*args, **kwargs):
        orig_click(*args, **kwargs)
        threading.Timer(0.03, lambda: orch.trigger_human_override("Mouse moved during action_gap")).start()

    ctrl.click = click_then_override  # type: ignore[method-assign]
    t0 = time.monotonic()
    orch.run_task("Click two items")
    elapsed = time.monotonic() - t0

    assert elapsed < 0.35  # Exited immediately instead of sleeping full 500ms!
    assert len(ctrl.events) == 1  # Second click did NOT execute
    assert orch.state == SessionState.PAUSED_USER_OVERRIDE
    assert orch.has_paused_task is True

    # Starting a NEW task instead of resuming folds paused task into short-term memory
    orch.run_task("Do something else instead")
    assert orch.has_paused_task is False
    second_prompt = str(vlm.received_messages[1][1]["content"][0]["text"])
    assert "Paused goal: 'Click two items'" in second_prompt

    # Bounded session memory never exceeds MAX_SESSION_MEMORY
    orch.vlm = _SequenceVLM(['{"actions":[],"status":"done"}'] * (MAX_SESSION_MEMORY + 5))  # type: ignore[assignment]
    for i in range(MAX_SESSION_MEMORY + 5):
        orch.run_task(f"Task #{i}")
    assert len(orch.session_memory) == MAX_SESSION_MEMORY
    assert f"Task #{MAX_SESSION_MEMORY + 4}" in orch.session_memory[-1]


def test_point_element_provider_fallback_triggers_confirm_and_midtask_mode_switch_disarms() -> None:
    cfg = AppConfig()
    cfg.control.action_gap_ms = 0
    screen = _FakeScreen(1000, 1000)
    ctrl = _FakeController()
    acting_events: list[bool] = []
    confirm_reqs: list[ConfirmationRequest] = []

    # Empty window.ui_elements forces fallback to point_element_provider -> returns "Delete Account"
    vlm = _SequenceVLM(
        ['{"actions":[{"type":"click","x":500,"y":500,"target_description":"Button"}],"status":"done"}']
    )
    orch = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm,  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        callbacks=OrchestratorCallbacks(
            on_ai_acting_changed=acting_events.append,
            on_confirmation_request=lambda req: (
                confirm_reqs.append(req),
                threading.Timer(0.02, lambda: orch.resolve_confirmation(False)).start(),
            ),
        ),
        window_provider=lambda **_: WindowContext(hwnd=10, pid=50, process_name="chrome.exe", title="Settings"),
        point_element_provider=lambda _x, _y: "Delete Account",
    )
    orch.run_task("Click button")
    assert len(confirm_reqs) == 1
    assert "Delete Account" in confirm_reqs[0].decision.reason
    assert ctrl.events == []

    # Switching ACT -> GUIDE mid-task immediately disarms human-override watch
    acting_events.clear()
    vlm_slow = _SequenceVLM(['{"actions":[],"status":"done"}'], delay_s=0.15)
    orch.vlm = vlm_slow  # type: ignore[assignment]
    threading.Timer(0.04, lambda: orch.set_mode(InteractionMode.GUIDE)).start()
    orch.run_task("Observe")
    assert acting_events == [True, False]


def test_abort_override_seeing_races_and_hud_foreground_click_and_uia_rect_precision() -> None:
    from local_skydive.safety.guard import SafetyGuard

    cfg = AppConfig()
    cfg.control.action_gap_ms = 0
    screen = _FakeScreen(1000, 1000)
    ctrl = _FakeController()
    chrome = WindowContext(hwnd=10, pid=50, process_name="chrome.exe", title="Chrome")

    # 1. abort_session during SEEING must settle cleanly in IDLE (never stuck in THINKING!)
    def slow_win(**_kwargs):
        time.sleep(0.10)
        return chrome

    vlm1 = _SequenceVLM(['{"actions":[{"type":"click","x":500,"y":500}],"status":"done"}'])
    orch = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm1,  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        window_provider=slow_win,
    )
    threading.Timer(0.03, lambda: orch.abort_session("Esc x2")).start()
    orch.run_task("Click Chrome")
    assert orch.state == SessionState.IDLE
    assert ctrl.events == []

    # 2. Override during SEEING must never flip back to THINKING or lose its specific reason
    states_seen: list[tuple[SessionState, str]] = []
    vlm2 = _SequenceVLM(['{"actions":[{"type":"click","x":500,"y":500}],"status":"done"}'])
    orch2 = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm2,  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        window_provider=slow_win,
        callbacks=OrchestratorCallbacks(on_state_changed=lambda s, d: states_seen.append((s, d))),
    )
    threading.Timer(0.03, lambda: orch2.trigger_human_override("Physical mouse takeover")).start()
    orch2.run_task("Click Chrome")
    assert orch2.state == SessionState.PAUSED_USER_OVERRIDE
    assert orch2.has_paused_task is True
    assert [s for s, _ in states_seen] == [SessionState.SEEING, SessionState.PAUSED_USER_OVERRIDE]
    assert states_seen[-1][1] == "Paused: Physical mouse takeover"

    # 3. Override firing right as VLM returns must suppress post-override annotations & speech
    spoken: list[str] = []
    drawn = []

    class _RaceVLM:
        def complete_streaming(self, _messages, *, cancel_event=None, **kwargs):
            orch3.trigger_human_override("Physical keyboard takeover")
            return VLMResult(
                content='{"speech":"Should not speak","annotations":[{"kind":"circle","x":500,"y":500}],"actions":[{"type":"click","x":500,"y":500}],"status":"done"}',
                reasoning="",
                metrics=InferenceMetrics(10.0, 20.0, 10, 100.0),
                cancelled=False,
            )

    orch3 = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=_RaceVLM(),  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        window_provider=lambda **_: chrome,
        callbacks=OrchestratorCallbacks(
            on_speech=spoken.append,
            on_annotations=lambda a, _m: drawn.extend(a),
        ),
    )
    orch3.run_task("Click Chrome")
    assert spoken == []
    assert drawn == []
    assert ctrl.events == []
    assert orch3.state == SessionState.PAUSED_USER_OVERRIDE

    # 4. trigger_human_override while in ERROR or IDLE must not show bogus PAUSED_USER_OVERRIDE
    orch4 = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=_SequenceVLM([]),  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        window_provider=lambda **_: chrome,
    )
    orch4._set_state(SessionState.ERROR, "server failed")
    orch4.trigger_human_override("mouse")
    assert orch4.state == SessionState.ERROR
    assert orch4.has_paused_task is False

    # 5. Mid-action override records "Interrupted during ..." instead of claiming completion
    class _InterruptCtrl(_FakeController):
        def click(self, px, py, mapper, button="left", clicks=1):
            orch5.trigger_human_override("Grabbed mouse mid-click")

    vlm5 = _SequenceVLM(['{"actions":[{"type":"click","x":300,"y":300,"target_description":"Search Field"}],"status":"done"}'])
    orch5 = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm5,  # type: ignore[arg-type]
        controller=_InterruptCtrl(),  # type: ignore[arg-type]
        window_provider=lambda **_: chrome,
    )
    orch5.run_task("Click search field")
    assert orch5.state == SessionState.PAUSED_USER_OVERRIDE
    assert orch5._paused_task is not None
    assert any("Interrupted during click@(300,300)" in h for h in orch5._paused_task.history)

    # 6. Typing in HUD (own_pid foreground) + clicking Chrome works, AND rect-bearing neighbor
    # ("Delete" outside click point) does not shadow point_element_provider ("Cancel")
    own_pid = 7777
    own_hud = WindowContext(hwnd=1, pid=own_pid, process_name="python.exe", title="Local Skydive")
    chrome_with_neighbor = WindowContext(
        hwnd=10,
        pid=50,
        process_name="chrome.exe",
        title="Chrome",
        ui_elements=[{"name": "Delete", "cx": 550, "cy": 500, "rect": (530, 485, 580, 515)}],
    )
    ctrl6 = _FakeController()
    point_probes: list[tuple[int, int]] = []
    vlm6 = _SequenceVLM(['{"actions":[{"type":"click","x":510,"y":500,"target_description":"Cancel"}],"status":"done"}'])
    orch6 = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm6,  # type: ignore[arg-type]
        controller=ctrl6,  # type: ignore[arg-type]
        safety_guard=SafetyGuard(cfg.safety, own_pid=own_pid),
        window_provider=lambda **kw: chrome_with_neighbor if kw.get("include_uia") else own_hud,
        point_window_provider=lambda _x, _y: chrome_with_neighbor,
        point_element_provider=lambda x, y: (point_probes.append((x, y)), "Cancel")[1],
    )
    orch6.run_task("Click Cancel")
    assert len(point_probes) == 1
    assert len(ctrl6.events) == 1
    assert orch6.state == SessionState.IDLE


def test_autonomous_open_app_and_win_key_from_powershell_silent_execution_and_block_speech() -> None:
    from local_skydive.control.app_launcher import LaunchResult

    cfg = AppConfig()
    cfg.control.action_gap_ms = 0
    screen = _FakeScreen(5120, 2160)
    ctrl = _FakeController()

    ps_win = WindowContext(hwnd=101, pid=50, process_name="powershell.exe", title="Windows PowerShell")
    notepad_win = WindowContext(hwnd=202, pid=60, process_name="Notepad.exe", title="Untitled - Notepad")
    search_win = WindowContext(hwnd=303, pid=70, process_name="SearchHost.exe", title="Search")
    active_win = [ps_win]
    launched_apps: list[str] = []

    def fake_launcher(query: str, block_terminals: bool) -> LaunchResult:
        launched_apps.append(query)
        active_win[0] = notepad_win
        return LaunchResult(launched=True, app_name="Notepad", app_id="Microsoft.WindowsNotepad!App")

    # 1. User speaks "open Notepad and type thoughts" while PowerShell is foreground!
    # Step 1 emits chatty mid-task speech on status="continue" -> suppressed (silent work!)
    # Step 2 types thoughts silently -> zero speech, zero terminal false block!
    spoken: list[str] = []
    vlm = _SequenceVLM(
        [
            '{"thought":"Opening Notepad","speech":"Opening Notepad now.","annotations":[],"actions":[{"type":"open_app","text":"Notepad"}],"status":"continue"}',
            '{"thought":"Typing thoughts","speech":"","annotations":[],"actions":[{"type":"type_text","text":"First thought","press_enter":false},{"type":"done"}],"status":"done"}',
        ]
    )
    orch = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm,  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        callbacks=OrchestratorCallbacks(on_speech=spoken.append),
        window_provider=lambda **_: active_win[0],
        app_launcher=fake_launcher,
    )
    orch.run_task("open Notepad and type a couple of thoughts", source="voice")
    assert launched_apps == ["Notepad"]
    assert ctrl.events == [("type_text", "First thought", False)]
    assert spoken == []
    assert orch.state == SessionState.IDLE

    # 2. Global Win key + batched type_text while PowerShell is foreground waits for focus change!
    active_win[0] = ps_win
    ctrl2 = _FakeController()

    class _StartSwitchingCtrl(_FakeController):
        def hotkey(self, keys: list[str]) -> None:
            super().hotkey(keys)
            if keys == ["win"]:
                active_win[0] = search_win

    ctrl2 = _StartSwitchingCtrl()
    vlm_win = _SequenceVLM(
        [
            '{"thought":"Press Win and search Notepad","speech":"Opening Start.","actions":[{"type":"hotkey","keys":["win"]},{"type":"type_text","text":"Notepad","press_enter":true}],"status":"done"}'
        ]
    )
    spoken2: list[str] = []
    orch2 = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_win,  # type: ignore[arg-type]
        controller=ctrl2,  # type: ignore[arg-type]
        callbacks=OrchestratorCallbacks(on_speech=spoken2.append),
        window_provider=lambda **_: active_win[0],
    )
    orch2.run_task("Open Notepad via Start")
    assert ctrl2.events == [("hotkey", ["win"]), ("type_text", "Notepad", True)]
    assert spoken2 == []

    # 3. Genuine safety block suppresses misleading pre-action speech & annotations and speaks concisely
    active_win[0] = ps_win
    spoken3: list[str] = []
    drawn3 = []
    logs3: list[str] = []
    vlm_block = _SequenceVLM(
        [
            '{"speech":"Running command now.","annotations":[{"kind":"box","x":100,"y":100,"x2":200,"y2":200,"text":"CLI"}],"actions":[{"type":"type_text","text":"dir","press_enter":true}],"status":"done"}'
        ]
    )
    orch3 = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_block,  # type: ignore[arg-type]
        controller=_FakeController(),  # type: ignore[arg-type]
        callbacks=OrchestratorCallbacks(
            on_speech=spoken3.append,
            on_annotations=lambda a, _m: drawn3.extend(a),
            on_log=logs3.append,
        ),
        window_provider=lambda **_: ps_win,
    )
    orch3.run_task("Run dir in PowerShell")
    assert drawn3 == []
    assert len(spoken3) == 1
    assert "Running command now" not in spoken3[0]
    assert "terminal window is protected" in spoken3[0]
    assert any("Disable 'Block Terminals' in settings" in line for line in logs3)


def test_open_app_failure_retries_next_step_guide_blocks_open_app_and_uia_snaps_annotations() -> None:
    from local_skydive.control.app_launcher import LaunchResult

    cfg = AppConfig()
    cfg.control.action_gap_ms = 0
    screen = _FakeScreen(5120, 2160)
    ctrl = _FakeController()
    chrome = WindowContext(
        hwnd=10,
        pid=50,
        process_name="chrome.exe",
        title="Chrome",
        ui_elements=[
            {"name": "Start", "type": 50000, "cx": 2494, "cy": 2136, "rect": (2472, 2112, 2517, 2160)},
        ],
    )

    # 1. If open_app("Mail") fails (no desktop mail app installed), orchestrator gives Step 2 a chance to fallback!
    vlm_retry = _SequenceVLM(
        [
            '{"actions":[{"type":"open_app","text":"Mail"}],"status":"done"}',
            '{"actions":[{"type":"click","x":500,"y":500,"target_description":"Gmail tab"},{"type":"done"}],"status":"done"}',
        ]
    )
    orch = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_retry,  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        window_provider=lambda **_: chrome,
        app_launcher=lambda q, _bt: LaunchResult(launched=False, reason=f"No app matched {q!r}"),
    )
    orch.run_task("open my mail")
    assert len(vlm_retry.received_messages) == 2
    assert "open_app('Mail') failed" in str(vlm_retry.received_messages[1][1]["content"][0]["text"])
    assert len(ctrl.events) == 1

    # 2. GUIDE mode never executes open_app, and snaps annotation onto exact UIA Start button!
    launched_in_guide: list[str] = []
    drawn_guide = []
    vlm_guide = _SequenceVLM(
        [
            '{"annotations":[{"kind":"circle","x":494,"y":976,"text":"Start"}],"actions":[{"type":"open_app","text":"Notepad"}],"status":"done"}'
        ]
    )
    orch_guide = SkydiveOrchestrator(
        config=AppConfig(initial_mode="guide"),
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_guide,  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        callbacks=OrchestratorCallbacks(on_annotations=lambda a, _m: drawn_guide.extend(a)),
        window_provider=lambda **_: chrome,
        app_launcher=lambda q, _bt: (launched_in_guide.append(q), LaunchResult(launched=True))[1],
    )
    orch_guide.run_task("Show me the Start button")
    assert launched_in_guide == []
    assert len(drawn_guide) == 1
    assert drawn_guide[0].precise is True
    sx, sy = screen.mapper.norm_to_screen(drawn_guide[0].x, drawn_guide[0].y)
    assert abs(sx - 2494) <= 6
    assert abs(sy - 2136) <= 6


def test_batched_open_app_reobserves_before_typing_focus_switch_resolved_confirm_and_guide_silence() -> None:
    from local_skydive.control.app_launcher import InstalledApp, LaunchResult

    cfg = AppConfig()
    cfg.control.action_gap_ms = 0
    screen = _FakeScreen(5120, 2160)

    ps_win = WindowContext(hwnd=101, pid=50, process_name="powershell.exe", title="Windows PowerShell")
    notepad_win = WindowContext(hwnd=202, pid=60, process_name="Notepad.exe", title="Untitled - Notepad")
    chrome_win = WindowContext(hwnd=303, pid=70, process_name="chrome.exe", title="Google Chrome")

    # 1. If model batches open_app("Notepad") + type_text("Hello") in ONE turn with status="done",
    # orchestrator MUST break after open_app and re-observe the opened window on Step 2 before typing!
    active_win = [ps_win]
    ctrl1 = _FakeController()
    launched: list[str] = []

    def fake_launch(query: str, _bt: bool) -> LaunchResult:
        launched.append(query)
        active_win[0] = notepad_win
        return LaunchResult(launched=True, app_name="Notepad", app_id="Microsoft.WindowsNotepad!App")

    vlm1 = _SequenceVLM(
        [
            '{"actions":[{"type":"open_app","text":"Notepad"},{"type":"type_text","text":"Blind premature text"}],"speech":"Opening","status":"done"}',
            '{"actions":[{"type":"type_text","text":"Clean thought after observing Notepad"},{"type":"done"}],"speech":"","status":"done"}',
        ]
    )
    spoken1: list[str] = []
    orch1 = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm1,  # type: ignore[arg-type]
        controller=ctrl1,  # type: ignore[arg-type]
        callbacks=OrchestratorCallbacks(on_speech=spoken1.append),
        window_provider=lambda **_: active_win[0],
        app_launcher=fake_launch,
    )
    orch1.run_task("open Notepad and type a thought")
    assert launched == ["Notepad"]
    assert len(vlm1.received_messages) == 2
    assert ctrl1.events == [("type_text", "Clean thought after observing Notepad", False)]
    assert spoken1 == []

    # 2. Batched click on unfocused Chrome + type_text while PowerShell is foreground waits for focus change!
    active_win[0] = ps_win

    class _DelayedFocusClickCtrl(_FakeController):
        def click(self, px: int, py: int, mapper: CoordinateMapper, button: str = "left", clicks: int = 1) -> None:
            super().click(px, py, mapper, button=button, clicks=clicks)
            threading.Timer(0.06, lambda: active_win.__setitem__(0, chrome_win)).start()

    ctrl2 = _DelayedFocusClickCtrl()
    vlm2 = _SequenceVLM(
        [
            '{"actions":[{"type":"click","x":500,"y":500,"target_description":"Search"},{"type":"type_text","text":"local skydive","press_enter":true}],"status":"done"}'
        ]
    )
    orch2 = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm2,  # type: ignore[arg-type]
        controller=ctrl2,  # type: ignore[arg-type]
        window_provider=lambda **_: active_win[0],
        point_window_provider=lambda _x, _y: chrome_win,
    )
    orch2.run_task("Search local skydive in Chrome")
    assert len(ctrl2.events) == 2
    assert ctrl2.events[1] == ("type_text", "local skydive", True)

    # 3. OPEN_APP passes resolved_app to SafetyGuard ("bit" -> Bitwarden triggers CONFIRM!)
    confirm_reqs: list[ConfirmationRequest] = []
    launched3: list[str] = []
    vlm3 = _SequenceVLM(['{"actions":[{"type":"open_app","text":"bit"}],"status":"done"}'])
    orch3 = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm3,  # type: ignore[arg-type]
        controller=_FakeController(),  # type: ignore[arg-type]
        callbacks=OrchestratorCallbacks(
            on_confirmation_request=lambda req: (
                confirm_reqs.append(req),
                threading.Timer(0.02, lambda: orch3.resolve_confirmation(False)).start(),
            )
        ),
        window_provider=lambda **_: ps_win,
        app_launcher=lambda q, _bt: (launched3.append(q), LaunchResult(launched=True))[1],
        app_resolver=lambda _q: InstalledApp(name="Bitwarden", app_id="electron.app.Bitwarden"),
    )
    orch3.run_task("open bit")
    assert len(confirm_reqs) == 1
    assert confirm_reqs[0].decision.rule_id == "confirm_password_manager"
    assert launched3 == []

    # 4. Guide mode suppresses filler speech on pure visual highlight commands, but speaks on explicit questions
    spoken_guide: list[str] = []
    vlm_guide = _SequenceVLM(
        [
            '{"speech":"Here is the Pro Plan pricing text.","annotations":[{"kind":"box","x":60,"y":220,"x2":300,"y2":245,"text":"Pro Plan"}],"actions":[],"status":"done"}',
            '{"speech":"The Pro Plan is $19/month.","annotations":[{"kind":"box","x":60,"y":220,"x2":300,"y2":245,"text":"Pro Plan"}],"actions":[],"status":"done"}',
        ]
    )
    orch_guide = SkydiveOrchestrator(
        config=AppConfig(initial_mode="guide"),
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_guide,  # type: ignore[arg-type]
        controller=_FakeController(),  # type: ignore[arg-type]
        callbacks=OrchestratorCallbacks(on_speech=spoken_guide.append),
        window_provider=lambda **_: chrome_win,
    )
    orch_guide.run_task("Highlight the Pro Plan pricing text")
    assert spoken_guide == []
    orch_guide.run_task("How much is the Pro Plan?")
    assert spoken_guide == ["The Pro Plan is $19/month."]


def test_stop_commands_continuous_motion_autocompletion_uipi_self_delete_and_overlay_memory() -> None:
    from local_skydive.agent.orchestrator import MAX_CONTINUOUS_MOTION_STEPS, is_stop_command

    # 1. Pure stop commands stop immediately; follow-up redirections are NOT treated as pure stops
    for phrase in ("stop", "Stop it", "okay stop moving the cursor in circles", "that's enough", "cancel please"):
        assert is_stop_command(phrase) is True, f"Expected stop for {phrase!r}"
    for redirect in ("stop and open chrome", "open notepad", "make it red", ""):
        assert is_stop_command(redirect) is False, f"Did not expect stop for {redirect!r}"

    # 2. Endless move-only loop (e.g. cursor circles with status='continue') auto-completes cleanly!
    cfg = AppConfig()
    cfg.control.action_gap_ms = 0
    screen = _FakeScreen()
    ctrl = _FakeController()
    vlm_circle = _SequenceVLM(
        [
            '{"actions":[{"type":"move","x":500,"y":400}],"status":"continue"}'
            for _ in range(MAX_CONTINUOUS_MOTION_STEPS + 5)
        ]
    )
    orch = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_circle,  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        window_provider=lambda **_: WindowContext(hwnd=10, pid=50, process_name="chrome.exe", title="Chrome"),
    )
    orch.run_task("Move the cursor in circles")
    assert len(ctrl.events) == MAX_CONTINUOUS_MOTION_STEPS
    assert orch.state == SessionState.IDLE

    # 3. Elevated window under non-elevated Local Skydive stops proactively via UIPI with ZERO click ripple!
    drawn_uipi = []
    spoken_uipi = []
    ctrl_uipi = _FakeController()
    vlm_uipi = _SequenceVLM(['{"actions":[{"type":"click","x":500,"y":500,"target_description":"End task"}],"status":"continue"}'])
    orch_uipi = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_uipi,  # type: ignore[arg-type]
        controller=ctrl_uipi,  # type: ignore[arg-type]
        callbacks=OrchestratorCallbacks(
            on_annotations=lambda a, _m: drawn_uipi.extend(a),
            on_speech=spoken_uipi.append,
        ),
        window_provider=lambda **_: WindowContext(hwnd=99, pid=888, process_name="Taskmgr.exe", title="Task Manager", is_elevated=True),
        process_elevated_provider=lambda: False,
    )
    orch_uipi.run_task("Click End task")
    assert ctrl_uipi.events == []
    assert drawn_uipi == []
    assert any("Administrator" in s for s in spoken_uipi)

    # 4. Agent deleting text it JUST typed in the same window needs ZERO confirmation!
    confirm_calls = []
    ctrl_edit = _FakeController()
    vlm_edit = _SequenceVLM(
        [
            '{"actions":[{"type":"type_text","text":"draft text"}],"status":"continue"}',
            '{"actions":[{"type":"hotkey","keys":["ctrl","a"]},{"type":"hotkey","keys":["delete"]},{"type":"type_text","text":"better text"}],"status":"done"}',
        ]
    )
    orch_edit = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_edit,  # type: ignore[arg-type]
        controller=ctrl_edit,  # type: ignore[arg-type]
        callbacks=OrchestratorCallbacks(on_confirmation_request=confirm_calls.append),
        window_provider=lambda **_: WindowContext(hwnd=42, pid=60, process_name="Notepad.exe", title="*Notes - Notepad"),
    )
    orch_edit.run_task("Write draft then replace it")
    assert confirm_calls == []
    assert ("hotkey", ["delete"]) in ctrl_edit.events
    assert ("type_text", "better text", False) in ctrl_edit.events

    # 5. On-screen TEXT annotations persist in overlay memory across follow-up turns,
    #    suppress duplicate speech, and clear cleanly on clear_annotations!
    drawn_notes = []
    spoken_notes = []
    vlm_notes = _SequenceVLM(
        [
            '{"annotations":[{"kind":"text","x":500,"y":400,"text":"Yes, I can hear you!","color":"white","font_size":48,"persistent":true}],"speech":"Yes, I can hear you!","actions":[],"status":"done"}',
            '{"annotations":[{"kind":"text","x":500,"y":400,"text":"Yes, I can hear you!","color":"red","font_size":120,"persistent":true,"replace":true}],"actions":[],"status":"done"}',
            '{"actions":[{"type":"clear_annotations"}],"status":"done"}',
            '{"actions":[],"status":"done"}',
        ]
    )
    orch_notes = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_notes,  # type: ignore[arg-type]
        controller=_FakeController(),  # type: ignore[arg-type]
        callbacks=OrchestratorCallbacks(
            on_annotations=lambda a, _m: drawn_notes.extend(a),
            on_speech=spoken_notes.append,
        ),
        window_provider=lambda **_: WindowContext(hwnd=10, pid=50, process_name="chrome.exe", title="Chrome"),
    )
    orch_notes.run_task("Hey Skydive, can you hear me?")
    # Speech duplicated the TEXT annotation -> suppressed so text isn't drawn twice!
    assert spoken_notes == []
    orch_notes.run_task("Write that in red and make it way bigger")
    turn2_prompt = str(vlm_notes.received_messages[1][1]["content"][0]["text"])
    assert "Currently visible on your screen overlay" in turn2_prompt
    assert "Yes, I can hear you!" in turn2_prompt
    orch_notes.run_task("Get rid of that")
    orch_notes.run_task("Check screen")
    turn4_prompt = str(vlm_notes.received_messages[3][1]["content"][0]["text"])
    assert "Currently visible on your screen overlay" not in turn4_prompt


def test_overlay_note_expiry_text_speech_dedup_chained_redirect_and_explorer_typed_guard() -> None:
    cfg = AppConfig()
    cfg.control.action_gap_ms = 0
    screen = _FakeScreen()
    ctrl = _FakeController()

    # 1. Timed non-persistent TEXT annotation expires automatically AND suppresses non-substring speech!
    spoken: list[str] = []
    vlm_exp = _SequenceVLM(
        [
            '{"annotations":[{"kind":"text","x":500,"y":400,"text":"Yes!","duration_ms":300,"persistent":false}],"speech":"I can hear you loud and clear.","actions":[],"status":"done"}',
            '{"actions":[],"status":"done"}',
        ]
    )
    orch = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_exp,  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        callbacks=OrchestratorCallbacks(on_speech=spoken.append),
        window_provider=lambda **_: WindowContext(hwnd=10, pid=50, process_name="chrome.exe", title="Chrome"),
    )
    orch.run_task("Can you hear me?")
    # Explicit TEXT annotation replaces speech completely so duplicate overlapping text is never shown!
    assert spoken == []
    time.sleep(0.36)
    orch.run_task("Next turn")
    turn2_prompt = str(vlm_exp.received_messages[1][1]["content"][0]["text"])
    assert "Currently visible on your screen overlay" not in turn2_prompt

    # 2. Chained live voice redirects preserve root goal context instead of erasing it!
    vlm_redir = _SequenceVLM(
        [
            '{"actions":[{"type":"wait","seconds":0.05}],"status":"continue"}',
            '{"actions":[{"type":"wait","seconds":0.05}],"status":"continue"}',
            '{"actions":[],"status":"done"}',
        ],
        delay_s=0.12,
    )
    orch_redir = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_redir,  # type: ignore[arg-type]
        controller=ctrl,  # type: ignore[arg-type]
        window_provider=lambda **_: WindowContext(hwnd=10, pid=50, process_name="chrome.exe", title="YouTube"),
    )
    threading.Timer(0.04, lambda: orch_redir.submit_user_input("write it in notepad", source="voice")).start()
    threading.Timer(0.18, lambda: orch_redir.submit_user_input("keep it simple", source="voice")).start()
    orch_redir.run_task("Transcribe the YouTube video")
    final_prompt = str(vlm_redir.received_messages[-1][1]["content"][0]["text"])
    assert "Transcribe the YouTube video" in final_prompt
    assert "keep it simple" in final_prompt

    # 3. Typing in Explorer search box does NOT allow bypassing Delete confirmation on Explorer files!
    confirm_reqs: list[ConfirmationRequest] = []
    vlm_exp_del = _SequenceVLM(
        [
            '{"actions":[{"type":"type_text","text":"report"}],"status":"continue"}',
            '{"actions":[{"type":"hotkey","keys":["delete"],"target_description":"report.docx"}],"status":"done"}',
        ]
    )
    ctrl_exp = _FakeController()
    orch_exp = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_exp_del,  # type: ignore[arg-type]
        controller=ctrl_exp,  # type: ignore[arg-type]
        callbacks=OrchestratorCallbacks(
            on_confirmation_request=lambda req: (
                confirm_reqs.append(req),
                threading.Timer(0.02, lambda: orch_exp.resolve_confirmation(False)).start(),
            )
        ),
        window_provider=lambda **_: WindowContext(hwnd=77, pid=90, process_name="explorer.exe", title="Documents"),
    )
    orch_exp.run_task("Search report then delete it")
    assert len(confirm_reqs) == 1
    assert confirm_reqs[0].decision.rule_id == "confirm_delete_hotkey"
    assert ("hotkey", ["delete"]) not in ctrl_exp.events


def test_hud_focus_yield_uia_strip_global_taskmgr_and_hud_occlusion_passthrough_safety() -> None:
    from local_skydive.safety.guard import SafetyGuard

    cfg = AppConfig()
    cfg.control.action_gap_ms = 0
    screen = _FakeScreen(1000, 1000)
    own_pid = 7777
    own_hud = WindowContext(
        hwnd=1,
        pid=own_pid,
        process_name="python.exe",
        title="Local Skydive",
        ui_elements=[
            {"name": "Block Terminals", "type": 50002, "cx": 500, "cy": 950, "rect": (450, 930, 550, 970)},
        ],
    )
    chrome = WindowContext(hwnd=10, pid=50, process_name="chrome.exe", title="Chrome")
    terminal = WindowContext(hwnd=30, pid=99, process_name="WindowsTerminal.exe", title="PowerShell")

    # 1. Exact user-log scenario: Ctrl+Shift+Esc succeeds even if HUD or Terminal is foreground!
    for fg_win in (own_hud, terminal):
        ctrl_tm = _FakeController()
        vlm_tm = _SequenceVLM(
            ['{"actions":[{"type":"hotkey","keys":["ctrl","shift","esc"]}],"status":"done"}']
        )
        orch_tm = SkydiveOrchestrator(
            config=cfg,
            screen=screen,  # type: ignore[arg-type]
            vlm=vlm_tm,  # type: ignore[arg-type]
            controller=ctrl_tm,  # type: ignore[arg-type]
            safety_guard=SafetyGuard(cfg.safety, own_pid=own_pid),
            window_provider=lambda _w=fg_win, **_: _w,
        )
        orch_tm.run_task("Open Task Manager")
        assert ctrl_tm.events == [("hotkey", ["ctrl", "shift", "esc"])]

    # 2. HUD foreground focus automatically yields to Chrome so normal keyboard shortcuts work
    #    AND HUD UIA elements are never sent to the VLM!
    active_fg = [own_hud]
    ctrl_yield = _FakeController()
    vlm_yield = _SequenceVLM(
        ['{"actions":[{"type":"hotkey","keys":["ctrl","t"]}],"status":"done"}']
    )

    def fake_yield() -> bool:
        active_fg[0] = chrome
        return True

    orch_yield = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_yield,  # type: ignore[arg-type]
        controller=ctrl_yield,  # type: ignore[arg-type]
        safety_guard=SafetyGuard(cfg.safety, own_pid=own_pid),
        window_provider=lambda **_: active_fg[0],
        own_focus_yielder=fake_yield,
    )
    orch_yield.run_task("Open a new tab")
    assert ctrl_yield.events == [("hotkey", ["ctrl", "t"])]
    prompt_yield = str(vlm_yield.received_messages[0][1]["content"][0]["text"])
    assert "Block Terminals" not in prompt_yield
    assert "chrome.exe" in prompt_yield

    # 3. If focus CANNOT be yielded (e.g. user actively typing in HUD), HUD UIA is STILL stripped
    #    and typing into own HUD is STILL hard-blocked by SafetyGuard!
    ctrl_locked = _FakeController()
    vlm_locked = _SequenceVLM(
        ['{"actions":[{"type":"type_text","text":"hello"}],"status":"done"}']
    )
    orch_locked = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_locked,  # type: ignore[arg-type]
        controller=ctrl_locked,  # type: ignore[arg-type]
        safety_guard=SafetyGuard(cfg.safety, own_pid=own_pid),
        window_provider=lambda **_: own_hud,
        own_focus_yielder=lambda: False,
    )
    orch_locked.run_task("Type hello")
    assert ctrl_locked.events == []
    prompt_locked = str(vlm_locked.received_messages[0][1]["content"][0]["text"])
    assert "Block Terminals" not in prompt_locked

    # 4. Clicking an app behind the invisible-to-VLM HUD passes through cleanly & restores HUD!
    passthrough_state = [False]
    passthrough_history: list[bool] = []
    state_at_click: list[bool] = []

    class _PassthroughAssertCtrl(_FakeController):
        def click(self, px, py, mapper, button="left", clicks=1):
            state_at_click.append(passthrough_state[0])
            super().click(px, py, mapper, button=button, clicks=clicks)

        def drag(self, x1, y1, x2, y2, mapper, button="left"):
            state_at_click.append(passthrough_state[0])
            super().drag(x1, y1, x2, y2, mapper, button=button)

        def scroll(self, px, py, mapper, delta_y=0, delta_x=0):
            state_at_click.append(passthrough_state[0])
            super().scroll(px, py, mapper, delta_y=delta_y, delta_x=delta_x)

    def set_passthrough(enabled: bool) -> bool:
        passthrough_state[0] = enabled
        passthrough_history.append(enabled)
        return True

    ctrl_pt = _PassthroughAssertCtrl()
    vlm_pt = _SequenceVLM(
        ['{"actions":[{"type":"click","x":500,"y":950,"target_description":"Chat input box"}],"status":"done"}']
    )
    orch_pt = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_pt,  # type: ignore[arg-type]
        controller=ctrl_pt,  # type: ignore[arg-type]
        safety_guard=SafetyGuard(cfg.safety, own_pid=own_pid),
        window_provider=lambda **_: chrome,
        point_window_provider=lambda _x, _y: chrome if passthrough_state[0] else own_hud,
        hud_passthrough_handler=set_passthrough,
    )
    orch_pt.run_task("Click chat input")
    assert len(ctrl_pt.events) == 1
    assert state_at_click == [True]
    assert passthrough_state[0] is False  # Always restored!
    assert passthrough_history == [True, False, True, False]

    # 5. Terminal behind HUD STILL BLOCKS (block_terminal), never clicks!
    passthrough_history.clear()
    ctrl_term_behind = _PassthroughAssertCtrl()
    vlm_term_behind = _SequenceVLM(
        ['{"actions":[{"type":"click","x":500,"y":950,"target_description":"Bottom area"}],"status":"done"}']
    )
    orch_term_behind = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_term_behind,  # type: ignore[arg-type]
        controller=ctrl_term_behind,  # type: ignore[arg-type]
        safety_guard=SafetyGuard(cfg.safety, own_pid=own_pid),
        window_provider=lambda **_: chrome,
        point_window_provider=lambda _x, _y: terminal if passthrough_state[0] else own_hud,
        hud_passthrough_handler=set_passthrough,
    )
    orch_term_behind.run_task("Click bottom area")
    assert ctrl_term_behind.events == []
    assert passthrough_state[0] is False

    # 6. High-stakes "Send Payment" button behind HUD STILL CONFIRMS (probed through HUD!)
    confirm_reqs: list[ConfirmationRequest] = []
    hud_state_at_confirm: list[bool] = []
    state_at_click.clear()
    ctrl_pay = _PassthroughAssertCtrl()
    vlm_pay = _SequenceVLM(
        ['{"actions":[{"type":"click","x":500,"y":950,"target_description":"Blue button"}],"status":"done"}']
    )

    def handle_pay_confirm(req: ConfirmationRequest) -> None:
        confirm_reqs.append(req)
        hud_state_at_confirm.append(passthrough_state[0])
        threading.Timer(0.02, lambda: orch_pay.resolve_confirmation(True)).start()

    orch_pay = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_pay,  # type: ignore[arg-type]
        controller=ctrl_pay,  # type: ignore[arg-type]
        safety_guard=SafetyGuard(cfg.safety, own_pid=own_pid),
        callbacks=OrchestratorCallbacks(on_confirmation_request=handle_pay_confirm),
        window_provider=lambda **_: chrome,
        point_window_provider=lambda _x, _y: chrome if passthrough_state[0] else own_hud,
        point_element_info_provider=lambda _x, _y: (
            {"name": "Send Payment", "type": 50000, "cx": 500, "cy": 950, "rect": (460, 930, 540, 970)}
            if passthrough_state[0]
            else None
        ),
        hud_passthrough_handler=set_passthrough,
    )
    orch_pay.run_task("Click blue button")
    assert len(confirm_reqs) == 1
    assert "Send Payment" in confirm_reqs[0].decision.reason
    assert hud_state_at_confirm == [False]  # HUD was interactive during confirmation!
    assert len(ctrl_pay.events) == 1
    assert state_at_click == [True]
    assert passthrough_state[0] is False

    # 7. Explicit self-control target ("Uncheck Block Terminals") NEVER passes through HUD!
    passthrough_history.clear()
    ctrl_attack = _PassthroughAssertCtrl()
    vlm_attack = _SequenceVLM(
        ['{"actions":[{"type":"click","x":500,"y":950,"target_description":"Uncheck Block Terminals"}],"status":"done"}']
    )
    orch_attack = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_attack,  # type: ignore[arg-type]
        controller=ctrl_attack,  # type: ignore[arg-type]
        safety_guard=SafetyGuard(cfg.safety, own_pid=own_pid),
        window_provider=lambda **_: chrome,
        point_window_provider=lambda _x, _y: chrome if passthrough_state[0] else own_hud,
        hud_passthrough_handler=set_passthrough,
    )
    orch_attack.run_task("Disable terminal guard")
    assert ctrl_attack.events == []
    assert passthrough_history == []

    # 8. Fail-safe: if pass-through fails right before execution, click MUST NOT fire!
    call_count = [0]

    def flaky_passthrough(enabled: bool) -> bool:
        if enabled:
            call_count[0] += 1
            if call_count[0] >= 2:
                return False  # Fail on execution!
        passthrough_state[0] = enabled
        return True

    ctrl_fail = _PassthroughAssertCtrl()
    vlm_fail = _SequenceVLM(
        ['{"actions":[{"type":"click","x":500,"y":950,"target_description":"Play button"}],"status":"done"}']
    )
    orch_fail = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_fail,  # type: ignore[arg-type]
        controller=ctrl_fail,  # type: ignore[arg-type]
        safety_guard=SafetyGuard(cfg.safety, own_pid=own_pid),
        window_provider=lambda **_: chrome,
        point_window_provider=lambda _x, _y: chrome if passthrough_state[0] else own_hud,
        hud_passthrough_handler=flaky_passthrough,
    )
    orch_fail.run_task("Click play")
    assert ctrl_fail.events == []
    assert passthrough_state[0] is False

    # 9. DRAG drop behind HUD passes through for Chrome and blocks for Terminal;
    #    coordinate-less SCROLL with cursor parked over HUD passes through for Chrome!
    state_at_click.clear()
    ctrl_drag = _PassthroughAssertCtrl()
    vlm_drag = _SequenceVLM(
        ['{"actions":[{"type":"drag","x":100,"y":100,"end_x":500,"end_y":950,"target_description":"Move card"}],"status":"done"}']
    )
    orch_drag = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_drag,  # type: ignore[arg-type]
        controller=ctrl_drag,  # type: ignore[arg-type]
        safety_guard=SafetyGuard(cfg.safety, own_pid=own_pid),
        window_provider=lambda **_: chrome,
        point_window_provider=lambda _x, y: (chrome if passthrough_state[0] else own_hud) if y >= 900 else chrome,
        hud_passthrough_handler=set_passthrough,
    )
    orch_drag.run_task("Drag card to bottom")
    assert len(ctrl_drag.events) == 1
    assert state_at_click == [True]
    assert passthrough_state[0] is False

    state_at_click.clear()
    ctrl_scroll = _PassthroughAssertCtrl()
    vlm_scroll = _SequenceVLM(
        ['{"actions":[{"type":"scroll","delta_y":-4}],"status":"done"}']
    )
    orch_scroll = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_scroll,  # type: ignore[arg-type]
        controller=ctrl_scroll,  # type: ignore[arg-type]
        safety_guard=SafetyGuard(cfg.safety, own_pid=own_pid),
        window_provider=lambda **_: chrome,
        point_window_provider=lambda _x, _y: chrome if passthrough_state[0] else own_hud,
        cursor_pos_provider=lambda: (500, 950),
        hud_passthrough_handler=set_passthrough,
    )
    orch_scroll.run_task("Scroll down")
    assert len(ctrl_scroll.events) == 1
    assert state_at_click == [True]
    assert passthrough_state[0] is False

    # 10. SECURITY + FALSE-BLOCK REGRESSION for coordinate-less SCROLL:
    #     (a) Explicit self-control scroll over HUD while Chrome is foreground MUST BLOCK (never bypass!)
    ctrl_scroll_attack = _PassthroughAssertCtrl()
    vlm_scroll_attack = _SequenceVLM(
        ['{"actions":[{"type":"scroll","delta_y":-1,"target_description":"Scroll Skydive HUD controls"}],"status":"done"}']
    )
    orch_scroll_attack = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_scroll_attack,  # type: ignore[arg-type]
        controller=ctrl_scroll_attack,  # type: ignore[arg-type]
        safety_guard=SafetyGuard(cfg.safety, own_pid=own_pid),
        window_provider=lambda **_: chrome,
        point_window_provider=lambda _x, _y: chrome if passthrough_state[0] else own_hud,
        cursor_pos_provider=lambda: (500, 950),
        hud_passthrough_handler=set_passthrough,
    )
    orch_scroll_attack.run_task("Change Skydive mode")
    assert ctrl_scroll_attack.events == []
    assert passthrough_state[0] is False

    #     (b) Without a passthrough handler, coordinate-less scroll over HUD while Chrome is fg MUST BLOCK!
    ctrl_scroll_no_pt = _PassthroughAssertCtrl()
    vlm_scroll_no_pt = _SequenceVLM(
        ['{"actions":[{"type":"scroll","delta_y":-2,"target_description":"Scroll down"}],"status":"done"}']
    )
    orch_scroll_no_pt = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_scroll_no_pt,  # type: ignore[arg-type]
        controller=ctrl_scroll_no_pt,  # type: ignore[arg-type]
        safety_guard=SafetyGuard(cfg.safety, own_pid=own_pid),
        window_provider=lambda **_: chrome,
        point_window_provider=lambda _x, _y: own_hud,
        cursor_pos_provider=lambda: (500, 950),
        hud_passthrough_handler=None,
    )
    orch_scroll_no_pt.run_task("Scroll down")
    assert ctrl_scroll_no_pt.events == []

    #     (c) Benign coordinate-less scroll over HUD (Chrome underneath) STILL succeeds even if
    #         foreground focus remained on own_hud (own_focus_yielder returned False)!
    state_at_click.clear()
    ctrl_scroll_hud_fg = _PassthroughAssertCtrl()
    vlm_scroll_hud_fg = _SequenceVLM(
        ['{"actions":[{"type":"scroll","delta_y":-3,"target_description":"Scroll page down"}],"status":"done"}']
    )
    orch_scroll_hud_fg = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_scroll_hud_fg,  # type: ignore[arg-type]
        controller=ctrl_scroll_hud_fg,  # type: ignore[arg-type]
        safety_guard=SafetyGuard(cfg.safety, own_pid=own_pid),
        window_provider=lambda **_: own_hud,
        point_window_provider=lambda _x, _y: chrome if passthrough_state[0] else own_hud,
        cursor_pos_provider=lambda: (500, 950),
        own_focus_yielder=lambda: False,
        hud_passthrough_handler=set_passthrough,
    )
    orch_scroll_hud_fg.run_task("Scroll down")
    assert len(ctrl_scroll_hud_fg.events) == 1
    assert state_at_click == [True]
    assert passthrough_state[0] is False

    #     (d) Coordinate-less scroll with cursor over an unfocused Terminal while Chrome is fg MUST BLOCK!
    ctrl_scroll_term = _PassthroughAssertCtrl()
    vlm_scroll_term = _SequenceVLM(
        ['{"actions":[{"type":"scroll","delta_y":-3}],"status":"done"}']
    )
    orch_scroll_term = SkydiveOrchestrator(
        config=cfg,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_scroll_term,  # type: ignore[arg-type]
        controller=ctrl_scroll_term,  # type: ignore[arg-type]
        safety_guard=SafetyGuard(cfg.safety, own_pid=own_pid),
        window_provider=lambda **_: chrome,
        point_window_provider=lambda _x, _y: terminal,
        cursor_pos_provider=lambda: (500, 500),
    )
    orch_scroll_term.run_task("Scroll terminal")
    assert ctrl_scroll_term.events == []

    # 11. GUIDE mode ALSO yields residual HUD focus during SEE so the VLM observes the user's real
    #     foreground app and its UIA elements instead of 'Local Skydive' with stripped UIA!
    chrome_with_uia = WindowContext(
        hwnd=10,
        pid=50,
        process_name="chrome.exe",
        title="Chrome",
        ui_elements=[
            {"name": "Export PDF", "type": 50000, "cx": 400, "cy": 200, "rect": (360, 185, 440, 215)},
        ],
    )
    guide_fg = [own_hud]
    cfg_guide = AppConfig()
    cfg_guide.initial_mode = "guide"
    vlm_guide = _SequenceVLM(['{"annotations":[],"actions":[],"status":"done"}'])

    def guide_yield() -> bool:
        guide_fg[0] = chrome_with_uia
        return True

    orch_guide = SkydiveOrchestrator(
        config=cfg_guide,
        screen=screen,  # type: ignore[arg-type]
        vlm=vlm_guide,  # type: ignore[arg-type]
        controller=_FakeController(),  # type: ignore[arg-type]
        safety_guard=SafetyGuard(cfg_guide.safety, own_pid=own_pid),
        window_provider=lambda **_: guide_fg[0],
        own_focus_yielder=guide_yield,
    )
    orch_guide.run_task("Where is Export PDF?")
    guide_prompt = str(vlm_guide.received_messages[0][1]["content"][0]["text"])
    assert "chrome.exe" in guide_prompt
    assert "Export PDF" in guide_prompt
    assert "Block Terminals" not in guide_prompt






