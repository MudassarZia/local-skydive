"""Resilient structured JSON parser for Qwen4 / Qwen3.5 VLM outputs."""

from __future__ import annotations

import json
import re

from local_skydive.models import ActionSpec, ActionType, AgentTurn, AnnotationKind, AnnotationSpec

THINK_BLOCK_RE = re.compile(r"<think>.*?(?:</think>|$)", re.DOTALL | re.IGNORECASE)
FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


def strip_thinking_and_fences(raw: str) -> str:
    text = THINK_BLOCK_RE.sub("", raw or "").strip()
    m = FENCE_RE.search(text)
    if m:
        return m.group(1).strip()
    return text


def extract_first_json_object(text: str) -> dict[str, object] | None:
    """Find and decode the first balanced JSON object inside arbitrary text."""
    start = text.find("{")
    if start == -1:
        return None
    depth = 0
    in_str = False
    escape = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if escape:
            escape = False
            continue
        if ch == "\\" and in_str:
            escape = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                candidate = text[start : idx + 1]
                try:
                    parsed = json.loads(candidate)
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    # Continue scanning in case an earlier brace was malformed prose
                    next_start = text.find("{", start + 1)
                    if next_start == -1:
                        return None
                    return extract_first_json_object(text[next_start:])
    return None


def _clamp_coord(val: object, default: float | None = None) -> float | None:
    if val is None or isinstance(val, bool):
        return default
    try:
        return max(0.0, min(1000.0, float(val)))
    except (TypeError, ValueError):
        return default


def _parse_int(val: object, default: int, *, lo: int | None = None, hi: int | None = None) -> int:
    if val is None or isinstance(val, bool):
        res = default
    else:
        try:
            res = int(round(float(val)))
        except (TypeError, ValueError):
            res = default
    if lo is not None:
        res = max(lo, res)
    if hi is not None:
        res = min(hi, res)
    return res


def _parse_annotation(raw: object) -> AnnotationSpec | None:
    if not isinstance(raw, dict):
        return None
    kind_raw = str(raw.get("kind", raw.get("type", "circle"))).strip().lower()
    try:
        kind = AnnotationKind(kind_raw)
    except ValueError:
        kind = AnnotationKind.CIRCLE

    # Support shorthand `point: [x, y]` or `bbox: [x1, y1, x2, y2]`
    x = _clamp_coord(raw.get("x"))
    y = _clamp_coord(raw.get("y"))
    x2 = _clamp_coord(raw.get("x2"))
    y2 = _clamp_coord(raw.get("y2"))

    if isinstance(raw.get("point"), (list, tuple)) and len(raw["point"]) >= 2:
        x = _clamp_coord(raw["point"][0], x)
        y = _clamp_coord(raw["point"][1], y)
    if isinstance(raw.get("bbox"), (list, tuple)) and len(raw["bbox"]) >= 4:
        x = _clamp_coord(raw["bbox"][0], x)
        y = _clamp_coord(raw["bbox"][1], y)
        x2 = _clamp_coord(raw["bbox"][2], x2)
        y2 = _clamp_coord(raw["bbox"][3], y2)

    radius_raw = raw.get("radius", 28.0)
    try:
        radius = max(4.0, min(400.0, float(radius_raw)))
    except (TypeError, ValueError):
        radius = 28.0

    dur_raw = raw.get("duration_ms", 4500)
    duration_ms = _parse_int(dur_raw, 4500, lo=300, hi=30000)

    return AnnotationSpec(
        kind=kind,
        x=500.0 if x is None else x,
        y=500.0 if y is None else y,
        x2=x2,
        y2=y2,
        radius=radius,
        text=str(raw.get("text", "") or ""),
        color=str(raw["color"]) if raw.get("color") else None,
        duration_ms=duration_ms,
        precise=bool(raw.get("precise", False)),
    )


def _parse_action(raw: object) -> ActionSpec | None:
    if not isinstance(raw, dict):
        return None
    type_raw = str(raw.get("type", raw.get("action", ""))).strip().lower()
    alias_map = {
        "left_click": "click",
        "single_click": "click",
        "type": "type_text",
        "write": "type_text",
        "press": "hotkey",
        "key": "hotkey",
        "key_combo": "hotkey",
        "open_app": "open_app",
        "launch_app": "open_app",
        "launch": "open_app",
        "start_app": "open_app",
        "open": "open_app",
        "run_app": "open_app",
        "zoom": "zoom_region",
        "finish": "done",
        "complete": "done",
        "ask": "ask_user",
    }
    type_raw = alias_map.get(type_raw, type_raw)
    try:
        atype = ActionType(type_raw)
    except ValueError:
        return None

    x = _clamp_coord(raw.get("x"))
    y = _clamp_coord(raw.get("y"))
    end_x = _clamp_coord(raw.get("end_x", raw.get("x2")))
    end_y = _clamp_coord(raw.get("end_y", raw.get("y2")))

    if isinstance(raw.get("coordinate"), (list, tuple)) and len(raw["coordinate"]) >= 2:
        x = _clamp_coord(raw["coordinate"][0], x)
        y = _clamp_coord(raw["coordinate"][1], y)
    if isinstance(raw.get("bbox"), (list, tuple)) and len(raw["bbox"]) >= 4:
        x = _clamp_coord(raw["bbox"][0], x)
        y = _clamp_coord(raw["bbox"][1], y)
        end_x = _clamp_coord(raw["bbox"][2], end_x)
        end_y = _clamp_coord(raw["bbox"][3], end_y)

    button = str(raw.get("button", "left")).strip().lower()
    if button not in {"left", "right", "middle"}:
        button = "left"
    clicks = 2 if atype == ActionType.DOUBLE_CLICK else _parse_int(raw.get("clicks", 1), 1, lo=1, hi=3)
    if atype == ActionType.RIGHT_CLICK:
        button = "right"

    risk_hint = str(raw.get("risk_hint", "low")).strip().lower()
    if risk_hint not in {"low", "medium", "high"}:
        risk_hint = "low"

    seconds_raw = raw.get("seconds", 0.5)
    try:
        seconds = max(0.05, min(5.0, float(seconds_raw)))
    except (TypeError, ValueError):
        seconds = 0.5

    keys_val = raw.get("keys", raw.get("key", []))
    text_val = raw.get("text", "")
    if atype == ActionType.OPEN_APP and not text_val:
        text_val = raw.get("app", raw.get("app_name", raw.get("name", "")))
    return ActionSpec(
        type=atype,
        x=x,
        y=y,
        end_x=end_x,
        end_y=end_y,
        button=button,  # type: ignore[arg-type]
        clicks=clicks,
        delta_x=_parse_int(raw.get("delta_x", 0), 0, lo=-50, hi=50),
        delta_y=_parse_int(raw.get("delta_y", 0), 0, lo=-50, hi=50),
        text=str(text_val or ""),
        press_enter=bool(raw.get("press_enter", False)),
        keys=keys_val,  # validator normalizes str or list
        seconds=seconds,
        target_description=str(raw.get("target_description", raw.get("description", "")) or ""),
        risk_hint=risk_hint,  # type: ignore[arg-type]
    )


def parse_agent_turn(raw_text: str) -> AgentTurn:
    """Parse raw model output into a validated AgentTurn; never throws on prose/malformed output."""
    cleaned = strip_thinking_and_fences(raw_text)
    obj = extract_first_json_object(cleaned)
    if obj is None:
        # Graceful fallback: treat plain text response as spoken reply requiring user input
        fallback_speech = cleaned[:240] if cleaned else "I didn't receive a clear action plan."
        return AgentTurn(
            thought="Model returned non-JSON prose; falling back to speech response.",
            speech=fallback_speech,
            annotations=[],
            actions=[],
            status="needs_user",
        )

    raw_anns = obj.get("annotations")
    if isinstance(raw_anns, dict):
        raw_anns = [raw_anns]
    elif not isinstance(raw_anns, list):
        raw_anns = []
    annotations = [a for item in raw_anns if (a := _parse_annotation(item)) is not None]

    raw_acts = obj.get("actions")
    if raw_acts is None and "action" in obj:
        raw_acts = [obj["action"]]
    elif isinstance(raw_acts, dict):
        raw_acts = [raw_acts]
    elif not isinstance(raw_acts, list):
        raw_acts = []
    actions = [a for item in raw_acts if (a := _parse_action(item)) is not None]

    status_raw = str(obj.get("status", "continue")).strip().lower()
    if status_raw not in {"continue", "done", "needs_user"}:
        status_raw = "continue"

    if any(a.type == ActionType.DONE for a in actions):
        status_raw = "done"
    elif any(a.type == ActionType.ASK_USER for a in actions):
        status_raw = "needs_user"

    return AgentTurn(
        thought=str(obj.get("thought", "") or ""),
        speech=str(obj.get("speech", "") or ""),
        annotations=annotations,
        actions=actions,
        status=status_raw,  # type: ignore[arg-type]
    )
