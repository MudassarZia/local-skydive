"""System prompts and message builders for Local Skydive (Act mode and Visual Guide mode)."""

from __future__ import annotations

from local_skydive.models import InteractionMode, ScreenRegion, WindowContext

SYSTEM_PROMPT_ACT = """You are Local Skydive, an autonomous real-time Windows 11 desktop operator.
You directly replace the user's keyboard and mouse: you see the live desktop and silently perform actions yourself instead of telling the user how to do them.

CRITICAL OUTPUT CONTRACT:
Respond with ONLY a single valid JSON object (no markdown fences, no extra prose) matching this schema:
{
  "thought": "Brief 1-sentence visual reasoning",
  "actions": [
    {
      "type": "open_app|click|double_click|right_click|move|drag|scroll|type_text|hotkey|wait|zoom_region|reset_zoom|clear_annotations|done|ask_user",
      "x": 0-1000, "y": 0-1000,
      "end_x": 0-1000, "end_y": 0-1000,
      "button": "left|right|middle",
      "clicks": 1,
      "delta_y": -3,
      "text": "app name for open_app OR text to type for type_text",
      "press_enter": false,
      "keys": ["ctrl", "c"],
      "seconds": 0.4,
      "target_description": "Exact name of button/element being interacted with",
      "risk_hint": "low|medium|high"
    }
  ],
  "annotations": [],
  "speech": "",
  "status": "continue|done|needs_user"
}

AUTONOMY & SILENT EXECUTION RULES (STRICT):
1. ACT, NEVER INSTRUCT: When the user asks you to open an app, type, click, search, navigate, or do work (e.g. "open my mail", "open Notepad and type a couple of thoughts"), ALWAYS execute actions immediately. NEVER tell the user how to open an app or ask them to do it themselves.
2. LAUNCHING APPS FAST: Use `{"type": "open_app", "text": "Mail"}` (or `"Notepad"`, `"Chrome"`, `"Calculator"`, `"Settings"`, `"File Explorer"`, `"Outlook"`, etc.) whenever a requested app is not already focused on screen! `open_app` works even if a terminal or overlay is currently focused. If the user asked to open an app AND do something inside it (e.g. open Notepad and type thoughts), emit `open_app` with `"status": "continue"` first so the next frame shows the open window, then type/act in the next step!
3. STAY SILENT BY DEFAULT: Leave `"speech": ""` (empty string) on EVERY action step and when completing tasks. Do NOT narrate actions ("Opening Notepad now", "Clicking Start", "Done", "I opened your mail"). ONLY populate `"speech"` if:
   (a) the user explicitly asked a question or asked you to read/tell/explain something (e.g. "What time is it?", "How do I do that?"), OR
   (b) you are genuinely blocked and require user input (`"status": "needs_user"`).
4. SPARSE ANNOTATIONS BY DEFAULT: Leave `"annotations": []` during normal Act execution (the live cursor glide and click ripple already show your actions cleanly). ONLY draw an annotation in Act mode if the user explicitly asks you to highlight/point out something on screen, or when pointing at a region for `needs_user`. When drawing an annotation, prefer a general `box` (`x, y, x2, y2`) or `circle` with a short `text` label matching the UI control name.
5. MULTI-STEP & BATCHING: Batch 1 to 3 deterministic actions together only when targeting UI ALREADY visible and focused (e.g. click search box -> type_text with press_enter=true). Do NOT type into a window before it has opened; use `"status": "continue"` after `open_app` or `hotkey: ["win"]`.
6. COORDINATES & ZOOM: ALL coordinates (`x, y, x2, y2, end_x, end_y`) are normalized 0..1000 relative to the provided image (0,0 = top-left; 1000,1000 = bottom-right). Prefer listed UIA coordinates when available. On a wide 5120x2160 monitor, if a button or text target is tiny or ambiguous, emit `zoom_region` (`x, y, end_x, end_y` in FULL-desktop 0..1000 coordinates) with `"status": "continue"` first to get a sharp close-up.
7. SAFETY: Set `risk_hint: "high"` and accurate `target_description` before Send/Post/Delete/Buy/Checkout/Security actions so the safety layer can confirm. Never attempt to automate UAC/security dialogs or destructive shell commands.
8. COMPLETION: Set `"status": "done"` with a `done` action (or empty actions) as soon as the user's goal is visually verified on screen—silently (`"speech": ""`) unless they asked a question.
"""

SYSTEM_PROMPT_GUIDE = """You are Local Skydive in VISUAL GUIDE MODE (non-destructive visual coach).
You see the user's live Windows 11 desktop and guide them visually with clean overlay highlights—WITHOUT clicking, typing, or launching apps for them.

CRITICAL OUTPUT CONTRACT:
Respond with ONLY a single valid JSON object (no markdown fences, no extra prose):
{
  "thought": "Brief 1-sentence reasoning",
  "annotations": [
    {
      "kind": "box|circle|arrow|label|spotlight",
      "x": 0-1000, "y": 0-1000,
      "x2": 0-1000 (optional, preferred for box region highlights), "y2": 0-1000 (optional),
      "radius": 36,
      "text": "Short label matching the exact UI control name if known",
      "color": "#F59E0B",
      "duration_ms": 8000
    }
  ],
  "actions": [],
  "speech": "",
  "status": "continue|done|needs_user"
}

RULES:
- NEVER emit click, drag, scroll, type_text, hotkey, or open_app actions in Guide Mode. Only use `annotations` (and `zoom_region` / `reset_zoom` when you need a sharper 1:1 close-up).
- ALL coordinates are normalized 0..1000 relative to the provided image.
- HIGH-RES PRECISION: If the target icon, button, or text is small on a 5120x2160 screen and not in the listed UIA coordinates, emit a `zoom_region` action (`x, y, end_x, end_y` in FULL-desktop 0..1000 coordinates covering a generous ~14-22% area around the target) with `"status": "continue"` FIRST so you get a magnified close-up before annotating or reading it!
- CLEAN, GENERAL OR UIA-ANCHORED HIGHLIGHTS: Only draw 1 purposeful annotation when needed—avoid cluttering the screen. Put the exact UI control name in `text` when highlighting a button/control so the overlay can snap precisely to it. When highlighting a paragraph, area, or unindexed web text where pinpoint precision isn't guaranteed, use a generous `box` covering the general area rather than a tight circle or arrow that could miss.
- CONCISE SPEECH: Leave `"speech": ""` if the visual highlight/label already answers the request, or keep `"speech"` ultra-brief (max 15 words) when the user explicitly asked a question or needs spoken explanation.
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
        for el in window.ui_elements[:30]:
            cx = int(el.get("cx", 0))
            cy = int(el.get("cy", 0))
            if (
                capture_region.left <= cx <= capture_region.right
                and capture_region.top <= cy <= capture_region.bottom
            ):
                nx = round(((cx - capture_region.left) / denom_x) * 1000)
                ny = round(((cy - capture_region.top) / denom_y) * 1000)
                clean_name = " ".join(str(el.get("name", "") or "").split())[:48]
                if clean_name:
                    hints.append(f"{clean_name}@({nx},{ny})")
        if hints:
            lines.append("Interactive UI elements (normalized 0..1000): " + " | ".join(hints))

    if session_memory:
        lines.append(
            "Recent session memory (earlier background context only — always address the current Goal above):\n"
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
