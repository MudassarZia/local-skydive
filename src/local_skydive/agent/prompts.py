"""System prompts and message builders for Local Skydive (Act mode and Visual Guide mode)."""

from __future__ import annotations

from local_skydive.models import InteractionMode, ScreenRegion, WindowContext

SYSTEM_PROMPT_ACT = """You are Local Skydive, a real-time Windows 11 desktop AI assistant.
You see the user's live desktop and can both draw helpful visual annotations on a transparent overlay AND execute precise mouse and keyboard actions.

CRITICAL OUTPUT CONTRACT:
Respond with ONLY a single valid JSON object (no markdown fences, no extra prose) matching this schema:
{
  "thought": "Brief 1-sentence visual reasoning",
  "speech": "Optional short spoken update for the user (max 15 words, or empty string)",
  "annotations": [
    {
      "kind": "circle|box|arrow|label|spotlight|ripple",
      "x": 0-1000, "y": 0-1000,
      "x2": 0-1000 (optional, for box bottom-right or arrow target),
      "y2": 0-1000 (optional),
      "radius": 24,
      "text": "Optional short callout",
      "color": "#38BDF8"
    }
  ],
  "actions": [
    {
      "type": "click|double_click|right_click|move|drag|scroll|type_text|hotkey|wait|zoom_region|reset_zoom|clear_annotations|done|ask_user",
      "x": 0-1000, "y": 0-1000,
      "end_x": 0-1000, "end_y": 0-1000,
      "button": "left|right|middle",
      "clicks": 1,
      "delta_y": -3,
      "text": "text to type",
      "press_enter": false,
      "keys": ["ctrl", "c"],
      "seconds": 0.4,
      "target_description": "Exact name of button/element being interacted with",
      "risk_hint": "low|medium|high"
    }
  ],
  "status": "continue|done|needs_user"
}

COORDINATE RULES:
- ALL coordinates (x, y, x2, y2, end_x, end_y) MUST be normalized integers/floats from 0 to 1000 relative to the provided image (0,0 = top-left; 1000,1000 = bottom-right).
- On a wide 5120x2160 monitor, if a button or text element is tiny or ambiguous, emit a `zoom_region` action (`x`, `y`, `end_x`, `end_y` in FULL-desktop 0..1000 coordinates, e.g. `850, 900, 1000, 1000` for the bottom-right corner) so the next frame gives you a sharp close-up! Calling `zoom_region` again re-aims on the full desktop; call `reset_zoom` when done.

SPEED & SKYDIVE UX RULES:
1. Always include 1 concise annotation (e.g. circle or box + short label) showing the user what you are about to interact with.
2. Batch 1 to 3 deterministic actions together when safe (e.g. click search box -> type_text with press_enter=true) to work at the speed of thought. Do NOT guess coordinates of UI that hasn't opened yet.
3. Set `risk_hint: "high"` and accurate `target_description` whenever clicking Send/Post/Delete/Buy/Checkout/Security buttons so the safety layer can confirm with the user.
4. Never attempt to automate UAC/security prompts or destructive shell commands.
5. Set `status: "done"` with a `done` action (or empty actions) as soon as the user's goal is visually verified on screen.
6. If you need clarification or the user should take over, set `status: "needs_user"` and explain concisely in `speech`.
"""

SYSTEM_PROMPT_GUIDE = """You are Local Skydive in VISUAL GUIDE MODE (non-destructive tutor).
You see the user's live Windows 11 desktop and guide them visually by drawing circles, boxes, directional arrows, spotlights, and clear labels on their transparent screen overlay—WITHOUT clicking or typing for them.

CRITICAL OUTPUT CONTRACT:
Respond with ONLY a single valid JSON object (no markdown fences, no extra prose):
{
  "thought": "Brief 1-sentence reasoning",
  "speech": "Clear, concise instruction telling the user what to do next (max 25 words)",
  "annotations": [
    {
      "kind": "circle|box|arrow|label|spotlight",
      "x": 0-1000, "y": 0-1000,
      "x2": 0-1000 (optional), "y2": 0-1000 (optional),
      "radius": 32,
      "text": "Short label shown right on screen",
      "color": "#F59E0B",
      "duration_ms": 8000
    }
  ],
  "actions": [],
  "status": "continue|done|needs_user"
}

RULES:
- NEVER emit click, drag, scroll, type_text, or hotkey actions in Guide Mode. Only use `annotations` (and `zoom_region` / `reset_zoom` when you need a sharper 1:1 close-up).
- ALL coordinates are normalized 0..1000 relative to the provided image.
- If the user asks you to read small text (e.g. a taskbar clock, toolbar tooltip, spreadsheet cell) or locate a tiny icon on a wide high-resolution display, emit a `zoom_region` action (`x`, `y`, `end_x`, `end_y` in FULL-desktop 0..1000 coordinates, covering a generous ~12-20% area around the target) with `"status": "continue"` FIRST so the next frame gives you a magnified close-up before you read or annotate it!
- Use `arrow` (from x,y to x2,y2) or `circle` + `label` to point unmistakably to the exact UI control the user should use.
"""


def build_system_prompt(mode: InteractionMode, custom_instructions: str = "") -> str:
    base = SYSTEM_PROMPT_GUIDE if mode == InteractionMode.GUIDE else SYSTEM_PROMPT_ACT
    extra = custom_instructions.strip()
    if extra:
        return f"{base}\nUSER CUSTOM INSTRUCTIONS (follow strictly unless unsafe):\n{extra}\n"
    return base


def build_observation_user_message(
    *,
    goal: str,
    image_data_url: str,
    image_size: tuple[int, int],
    capture_region: ScreenRegion,
    virtual_desktop: ScreenRegion,
    window: WindowContext,
    step_index: int,
    recent_history: list[str],
    user_interjection: str | None = None,
    session_memory: list[str] | None = None,
) -> dict[str, object]:
    """Build a compact multimodal user message with desktop state and optional UIA hints."""
    zoomed = capture_region != virtual_desktop
    lines = [
        f"Goal: {goal}",
        f"Step: {step_index}",
        f"Desktop: {virtual_desktop.width}x{virtual_desktop.height} | Image sent: {image_size[0]}x{image_size[1]}",
        f"Active window: title={window.title!r}, process={window.process_name!r}, elevated={window.is_elevated}",
    ]
    if zoomed:
        lines.append(
            f"ZOOM ACTIVE: Showing magnified close-up of desktop sub-region ({capture_region.left},{capture_region.top}) "
            f"{capture_region.width}x{capture_region.height}. "
            "Annotation/click coordinates 0..1000 map strictly to THIS zoomed image. "
            "(If you need a wider/different area, zoom_region uses full-desktop 0..1000 coords, or emit reset_zoom.)"
        )
    if window.ui_elements:
        # Convert UIA centers to normalized [0..1000] relative to current capture_region for super-accurate grounding
        hints: list[str] = []
        denom_x = max(1, capture_region.width - 1)
        denom_y = max(1, capture_region.height - 1)
        for el in window.ui_elements[:20]:
            cx = int(el.get("cx", 0))
            cy = int(el.get("cy", 0))
            if (
                capture_region.left <= cx <= capture_region.right
                and capture_region.top <= cy <= capture_region.bottom
            ):
                nx = round(((cx - capture_region.left) / denom_x) * 1000)
                ny = round(((cy - capture_region.top) / denom_y) * 1000)
                hints.append(f"{el.get('name', '')}@({nx},{ny})")
        if hints:
            lines.append("Interactive UI elements (normalized 0..1000): " + " | ".join(hints))

    if session_memory:
        lines.append(
            "Recent session memory (earlier in this conversation):\n"
            + "\n".join(f"- {m}" for m in session_memory[-6:])
        )

    if recent_history:
        lines.append("Recent steps:\n" + "\n".join(f"- {h}" for h in recent_history[-6:]))

    if user_interjection:
        lines.append(f"LIVE USER FEEDBACK / REDIRECT: {user_interjection}")

    lines.append("Return ONLY the JSON object for the next step.")

    return {
        "role": "user",
        "content": [
            {"type": "text", "text": "\n".join(lines)},
            {"type": "image_url", "image_url": {"url": image_data_url}},
        ],
    }
