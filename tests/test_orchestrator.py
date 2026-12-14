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

