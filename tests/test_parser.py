"""Unit tests for resilient Qwen4 / Qwen3.5 VLM output parser."""

from __future__ import annotations

from local_skydive.agent.parser import parse_agent_turn
from local_skydive.models import ActionType, AnnotationKind


def test_parses_thinking_blocks_and_fenced_json() -> None:
    raw = """<think>
The search icon is in the top bar around (300, 40). Let's click and type.
</think>
```json
{
  "thought": "Clicking Chrome address bar and searching.",
  "speech": "Opening GitHub now.",
  "annotations": [
    {"kind": "circle", "x": 300, "y": 40, "text": "Address Bar"}
  ],
  "actions": [
    {"type": "left_click", "coordinate": [300, 40], "target_description": "Address Bar"},
    {"type": "type", "text": "https://github.com", "press_enter": true}
  ],
  "status": "continue"
}
```"""
    turn = parse_agent_turn(raw)
    assert turn.speech == "Opening GitHub now."
    assert len(turn.annotations) == 1
    assert turn.annotations[0].kind == AnnotationKind.CIRCLE
    assert len(turn.actions) == 2
    assert turn.actions[0].type == ActionType.CLICK
    assert (turn.actions[0].x, turn.actions[0].y) == (300.0, 40.0)
    assert turn.actions[1].type == ActionType.TYPE_TEXT
    assert turn.actions[1].press_enter is True
    assert turn.status == "continue"


def test_handles_hotkey_shorthand_clamping_and_aliases() -> None:
    raw = """Here is the plan:
    {
      "annotations": {"kind": "arrow", "bbox": [-10, 20, 1200, 500], "text": "Look here"},
      "action": {"type": "key_combo", "key": "ctrl+shift+p", "risk_hint": "medium"},
      "status": "done"
    }"""
    turn = parse_agent_turn(raw)
    assert len(turn.annotations) == 1
    assert turn.annotations[0].x == 0.0
    assert turn.annotations[0].x2 == 1000.0
    assert len(turn.actions) == 1
    assert turn.actions[0].type == ActionType.HOTKEY
    assert turn.actions[0].keys == ["ctrl", "shift", "p"]
    assert turn.status == "done"


def test_malformed_or_empty_output_falls_back_gracefully() -> None:
    turn = parse_agent_turn("Sorry, I cannot see the button right now.")
    assert turn.status == "needs_user"
    assert turn.actions == []
    assert "cannot see" in turn.speech

    empty = parse_agent_turn("")
    assert empty.status == "needs_user"
    assert empty.actions == []


def test_malformed_numeric_and_scalar_collection_fields_never_crash() -> None:
    turn1 = parse_agent_turn('{"actions":[{"type":"click","x":true,"y":"500","clicks":"two"}]}')
    assert len(turn1.actions) == 1
    assert turn1.actions[0].x is None
    assert turn1.actions[0].y == 500.0
    assert turn1.actions[0].clicks == 1

    turn2 = parse_agent_turn('{"actions":[{"type":"scroll","delta_y":"down","delta_x":"-3.6"}]}')
    assert len(turn2.actions) == 1
    assert turn2.actions[0].delta_y == 0
    assert turn2.actions[0].delta_x == -4

    turn3 = parse_agent_turn('{"annotations": 123, "actions": 456, "status": "done"}')
    assert turn3.annotations == []
    assert turn3.actions == []
    assert turn3.status == "done"


def test_parses_open_app_aliases_and_precise_annotation_flag() -> None:
    raw = """{
      "thought": "Launching Mail and highlighting icon",
      "actions": [
        {"type": "open_app", "text": "Mail"},
        {"type": "launch_app", "app": "Notepad"},
        {"type": "open", "app_name": "Calculator"}
      ],
      "annotations": [
        {"kind": "box", "x": 100, "y": 100, "x2": 200, "y2": 200, "text": "Inbox", "precise": true}
      ],
      "speech": "",
      "status": "continue"
    }"""
    turn = parse_agent_turn(raw)
    assert turn.speech == ""
    assert [(a.type, a.text) for a in turn.actions] == [
        (ActionType.OPEN_APP, "Mail"),
        (ActionType.OPEN_APP, "Notepad"),
        (ActionType.OPEN_APP, "Calculator"),
    ]
    assert len(turn.annotations) == 1
    assert turn.annotations[0].precise is True


def test_parses_skydive_screen_text_sizes_freehand_and_misnested_annotations_in_actions() -> None:
    # 1. Explicit TEXT + FREEHAND + named font_size + replace + persistent + screen_text alias
    raw = """{
      "thought": "Write big red text and sketch checkmark",
      "annotations": [
        {"kind": "text", "x": 500, "y": 400, "text": "Yes, I can hear you!", "color": "red", "size": "huge", "persistent": true, "replace": true},
        {"kind": "freehand", "points": [[100, 100], [150, 160], [240, 80]], "color": "lime"}
      ],
      "screen_text": "Yes, I can hear you!",
      "actions": [],
      "status": "done"
    }"""
    turn = parse_agent_turn(raw)
    assert turn.speech == "Yes, I can hear you!"
    assert len(turn.annotations) == 2
    t_ann, f_ann = turn.annotations
    assert t_ann.kind == AnnotationKind.TEXT
    assert t_ann.color == "red"
    assert t_ann.font_size == 96
    assert t_ann.persistent is True
    assert t_ann.replace is True
    assert f_ann.kind == AnnotationKind.FREEHAND
    assert len(f_ann.points) == 3

    # 2. Mis-nested `{"type": "text", ...}` or `{"type": "annotations", "items": [...]}` inside `actions`
    #    is automatically promoted into `annotations` instead of being silently dropped!
    raw_nested = """{
      "thought": "Update text",
      "actions": [
        {"type": "text", "x": 500, "y": 450, "text": "BIG RED", "color": "red", "font_size": 120, "replace": true},
        {"type": "annotations", "items": [{"kind": "line", "x": 100, "y": 200, "x2": 300, "y2": 200, "color": "yellow"}]}
      ],
      "status": "done"
    }"""
    turn2 = parse_agent_turn(raw_nested)
    assert turn2.actions == []
    assert len(turn2.annotations) == 2
    assert turn2.annotations[0].kind == AnnotationKind.TEXT
    assert turn2.annotations[0].text == "BIG RED"
    assert turn2.annotations[0].font_size == 120
    assert turn2.annotations[1].kind == AnnotationKind.LINE

    # 3. Mis-nested `{"kind": "text", ...}` without `"type"`, `clear_screen` alias, and `"content"` text key
    raw_extra = """{
      "annotations": [{"kind": "text", "content": "Hello from content"}],
      "actions": [
        {"kind": "text", "text": "Promoted via kind"},
        {"type": "clear_screen"}
      ],
      "status": "done"
    }"""
    turn3 = parse_agent_turn(raw_extra)
    assert [a.text for a in turn3.annotations] == ["Hello from content", "Promoted via kind"]
    assert [a.type for a in turn3.actions] == [ActionType.CLEAR_ANNOTATIONS]



