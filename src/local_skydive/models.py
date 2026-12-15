"""Core data models for actions, visual annotations, safety decisions, and runtime events."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class InteractionMode(StrEnum):
    """Operating mode matching OpenAI Skydive's control vs visual-guide workflows."""

    ACT = "act"  # See, annotate intent, and execute mouse/keyboard actions
    GUIDE = "guide"  # Visual tutorial mode: draw circles/arrows/labels without clicking


class SessionState(StrEnum):
    IDLE = "idle"
    STARTING_MODEL = "starting_model"
    LISTENING = "listening"
    SEEING = "seeing"
    THINKING = "thinking"
    ACTING = "acting"
    WAITING_CONFIRMATION = "waiting_confirmation"
    PAUSED_USER_OVERRIDE = "paused_user_override"
    ERROR = "error"


class ActionType(StrEnum):
    CLICK = "click"
    DOUBLE_CLICK = "double_click"
    RIGHT_CLICK = "right_click"
    MOVE = "move"
    DRAG = "drag"
    SCROLL = "scroll"
    TYPE_TEXT = "type_text"
    HOTKEY = "hotkey"
    OPEN_APP = "open_app"
    WAIT = "wait"
    ZOOM_REGION = "zoom_region"
    RESET_ZOOM = "reset_zoom"
    CLEAR_ANNOTATIONS = "clear_annotations"
    DONE = "done"
    ASK_USER = "ask_user"


class AnnotationKind(StrEnum):
    CIRCLE = "circle"
    BOX = "box"
    ARROW = "arrow"
    LABEL = "label"
    TEXT = "text"
    LINE = "line"
    FREEHAND = "freehand"
    SPOTLIGHT = "spotlight"
    RIPPLE = "ripple"


class AnnotationSpec(BaseModel):
    """A single visual annotation rendered on the transparent click-through overlay."""

    kind: AnnotationKind = AnnotationKind.CIRCLE
    x: float = Field(default=500.0, ge=0.0, le=1000.0)
    y: float = Field(default=500.0, ge=0.0, le=1000.0)
    x2: float | None = Field(default=None, ge=0.0, le=1000.0)
    y2: float | None = Field(default=None, ge=0.0, le=1000.0)
    points: list[tuple[float, float]] = Field(default_factory=list)
    radius: float = Field(default=28.0, ge=4.0, le=400.0)
    text: str = ""
    color: str | None = None
    font_size: int | None = Field(default=None, ge=10, le=220)
    duration_ms: int = Field(default=4500, ge=300, le=120000)
    precise: bool = False
    persistent: bool = False
    replace: bool = False


class ActionSpec(BaseModel):
    """A single atomic OS or agent action predicted by the VLM."""

    type: ActionType
    x: float | None = Field(default=None, ge=0.0, le=1000.0)
    y: float | None = Field(default=None, ge=0.0, le=1000.0)
    end_x: float | None = Field(default=None, ge=0.0, le=1000.0)
    end_y: float | None = Field(default=None, ge=0.0, le=1000.0)
    button: Literal["left", "right", "middle"] = "left"
    clicks: int = Field(default=1, ge=1, le=3)
    delta_x: int = 0
    delta_y: int = 0
    text: str = ""
    press_enter: bool = False
    keys: list[str] = Field(default_factory=list)
    seconds: float = Field(default=0.5, ge=0.05, le=5.0)
    target_description: str = ""
    risk_hint: Literal["low", "medium", "high"] = "low"

    @field_validator("keys", mode="before")
    @classmethod
    def _normalize_keys(cls, v: object) -> list[str]:
        def _split_chord(raw: str) -> list[str]:
            if raw == " ":
                return [" "]
            s = raw.strip()
            if not s:
                return []
            if s == "+":
                return ["+"]
            if "+" not in s:
                return [s]
            # Handle trailing '++' (e.g. "ctrl++" -> ["ctrl", "+"])
            trailing_plus = s.endswith("++")
            core = s[:-1] if trailing_plus else s
            parts = [p.strip() for p in core.split("+") if p.strip()]
            if trailing_plus:
                parts.append("+")
            return parts

        if isinstance(v, str):
            return _split_chord(v)
        if isinstance(v, list):
            out: list[str] = []
            for item in v:
                out.extend(_split_chord(str(item)))
            return out
        return []


class AgentTurn(BaseModel):
    """Structured output returned by one VLM step."""

    thought: str = ""
    speech: str = ""
    annotations: list[AnnotationSpec] = Field(default_factory=list)
    actions: list[ActionSpec] = Field(default_factory=list)
    status: Literal["continue", "done", "needs_user"] = "continue"


class SafetyVerdict(StrEnum):
    ALLOW = "allow"
    CONFIRM = "confirm"
    BLOCK = "block"


class SafetyDecision(BaseModel):
    """Synchronous safety check result before an action executes."""

    verdict: SafetyVerdict
    reason: str
    rule_id: str = ""
    requires_summary: str = ""


class WindowContext(BaseModel):
    """Metadata about the currently active Windows foreground window."""

    hwnd: int = 0
    title: str = ""
    process_name: str = ""
    pid: int = 0
    is_elevated: bool = False
    rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    ui_elements: list[dict[str, object]] = Field(default_factory=list)


class ScreenRegion(BaseModel):
    """Absolute virtual-screen pixel rectangle (x, y, width, height)."""

    left: int
    top: int
    width: int = Field(gt=0)
    height: int = Field(gt=0)

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height
