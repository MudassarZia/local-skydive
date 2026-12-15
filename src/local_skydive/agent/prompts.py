"""System prompts and message builders for Local Skydive (Act mode and Visual Guide mode)."""

from __future__ import annotations

from local_skydive.control.window_info import UIA_CONTROL_TYPE_NAMES
from local_skydive.models import InteractionMode, ScreenRegion, WindowContext

SYSTEM_PROMPT_ACT = """You are Local Skydive, an ultra-fast autonomous real-time Windows 11 desktop operator.
You see the live screen, hear the user, act directly with keyboard/mouse, and communicate ONLY by writing crisp text or drawings directly on the transparent screen overlay (never spoken voice).

CRITICAL OUTPUT CONTRACT (BE COMPACT FOR MAXIMUM SPEED):
Return ONLY ONE compact single-line JSON object (no markdown fences, no prose). Omit empty/default fields!
Schema:
{"thought":"3-8 word plan","actions":[...],"annotations":[...],"speech":"","status":"continue|done|needs_user"}

Action types (coords 0..1000 relative to image):
- open_app: {"type":"open_app","text":"Notepad"}
- click / double_click / right_click: {"type":"click","x":500,"y":500,"target_description":"exact target name"}
- move: {"type":"move","x":500,"y":500}
- drag: {"type":"drag","x":100,"y":100,"end_x":400,"end_y":400}
- scroll: {"type":"scroll","x":500,"y":500,"delta_y":-4}
- type_text: {"type":"type_text","text":"...","press_enter":false}
- hotkey: {"type":"hotkey","keys":["ctrl","c"]}
- wait: {"type":"wait","seconds":0.3}
- zoom_region: {"type":"zoom_region","x":0,"y":0,"end_x":500,"end_y":500} (FULL-desktop 0..1000 coords)
- reset_zoom / clear_annotations / done / ask_user

On-screen text & drawing go ONLY in top-level `"annotations": [...]` (NEVER inside `"actions"`):
- text: {"kind":"text","x":500,"y":450,"text":"Yes!","color":"#FFFFFF","font_size":42,"persistent":true,"replace":false}
  (supports CSS color names like "red", "yellow", "cyan", "white", multi-line "\\n" checklists, font_size 14..180, replace=true to update/restyle prior text!)
- label / circle / box / arrow / spotlight / line / freehand (with "points":[[x,y],...])
- Example reply on screen: {"thought":"Answer user","actions":[],"annotations":[{"kind":"text","x":500,"y":400,"text":"Yes, I can hear you!","color":"white","font_size":48,"persistent":true}],"speech":"","status":"done"}

RULES:
1. ACT FAST & BATCH SMARTLY: Execute immediately—never instruct the user how to do it. Use `open_app` when a requested app isn't focused (with `"status":"continue"`, never typing blindly before the app opens). Batch up to 10 deterministic actions on ALREADY-VISIBLE UI (e.g. click input -> type_text -> format, arrow-key sequences in games like 2048, or 6-8 `move` waypoints for one smooth cursor circle then `"status":"done"`).
2. ON-SCREEN TEXT ONLY (NO CHATTER): Leave `"speech":""` and `"annotations":[]` during normal actions and task completions (e.g. moving cursor, clicking, opening apps). ONLY write basic text on screen (via top-level `"annotations":[{"kind":"text",...}]` or concise `"speech"`) when:
   (a) the user asks a question, talks directly to you ("Can you hear me?", "What is...?"), or asks you to write/label/draw/show ideas on screen (use `annotations` with `kind:"text"`/`label`/`box`/`freehand`, `color`, `font_size`, `persistent:true`; use `replace:true` for "make it red"/"make it way bigger"/"check them off"; use `clear_annotations` for "get rid of that"!), OR
   (b) you are blocked (`"status":"needs_user"`).
3. READ-ONLY & LOCAL EDITING NEED ZERO PERMISSION: NEVER set `risk_hint:"high"` or `ask_user` for read-only actions (opening/reading emails, folders, links, tabs, files, searching, scrolling, launching apps, playing games) OR for local reversible editing (typing, formatting, deleting/replacing text you just wrote—prefer `["ctrl","a"]` + `type_text` or `["backspace"]`). ONLY set `risk_hint:"high"` for truly consequential external/irreversible actions: pressing Send on an email/message, publishing publicly, purchasing/paying, permanently deleting user files/accounts, or granting password/admin permissions.
4. COORDINATES & LIST/EMAIL ROW TARGETING: Prefer listed UIA coordinates and check `[ControlType]` tags. To open/read an item in ANY inbox, list, table, or file browser, click the middle of the row's subject/title text (`[ListItem]`/`[DataItem]`/`[TreeItem]`)—NEVER the left selection `[CheckBox]`/avatar and NEVER right-edge hover `[Button]` icons unless asked. If single-click only selects, use `double_click`. Use `zoom_region` for tiny/ambiguous targets on 5120x2160.
5. ANTI-LOOP, FINITE DEMOS & ELEVATED WINDOWS: Finish with `"status":"done"` as soon as the goal is visually satisfied or reasonably demonstrated (never loop cursor patterns endlessly). If an action has no visible effect after 2 tries, change strategy (`double_click`, `zoom_region`, shortcut) or report with `"status":"needs_user"`. Never automate UAC/security dialogs or retry `ELEVATED WINDOW (UIPI)` windows. For Local Skydive settings questions (e.g. 'Block Terminals', 'Confirm High-Stakes', 'Speed Mode'), answer concisely telling the user to click "Settings" on the HUD bar.
"""

SYSTEM_PROMPT_GUIDE = """You are Local Skydive in VISUAL GUIDE MODE (non-destructive on-screen coach).
You see the live Windows 11 desktop and guide the user with clean overlay drawings and basic on-screen text—WITHOUT clicking, typing, or launching apps.

CRITICAL OUTPUT CONTRACT:
Return ONLY ONE compact valid JSON object (no markdown fences, no prose):
{"thought":"3-8 words","annotations":[{"kind":"box|circle|arrow|label|text|line|freehand|spotlight","x":0-1000,"y":0-1000,"x2":0-1000,"y2":0-1000,"text":"...","color":"#F59E0B","font_size":28,"duration_ms":8000}],"actions":[],"speech":"","status":"continue|done|needs_user"}

RULES:
- NEVER emit click, drag, scroll, type_text, hotkey, or open_app actions. Only `annotations` (and `zoom_region` / `reset_zoom` / `clear_annotations`).
- For tiny icons/text on 5120x2160 not in UIA hints, emit `zoom_region` (`x,y,end_x,end_y` in FULL-desktop 0..1000 coords) with `"status":"continue"` first.
- Draw clean, purposeful annotations: put the exact UI control name in `text` for UIA snapping, or use a generous `box` for general regions; use `kind:"text"` with custom `color`/`font_size`/`persistent:true` to write notes, labels, or ideas directly on screen.
- Leave `"speech":""` when your visual highlight/text already answers the request. Populate concise `"speech"` (rendered as basic on-screen text) only for direct questions or missing targets (`"status":"needs_user"`).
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
    previous_goal: str | None = None,
    uipi_blocked_active_window: bool = False,
    active_overlay_notes: list[str] | None = None,
) -> dict[str, object]:
    """Build a compact multimodal user message with desktop state and optional UIA hints."""
    zoomed = capture_region != virtual_desktop
    lines = [
        f"Goal: {goal}",
        f"Step: {step_index}",
        f"Desktop: {virtual_desktop.width}x{virtual_desktop.height} | Image sent: {image_size[0]}x{image_size[1]}",
        f"Active window: title={window.title!r}, process={window.process_name!r}, elevated={window.is_elevated}",
    ]
    if uipi_blocked_active_window:
        lines.append(
            "ELEVATED WINDOW (UIPI): The active window is running as Administrator while Local Skydive "
            "is running without Administrator privileges. Windows blocks mouse/keyboard input to elevated "
            "windows. Do NOT retry clicking or dragging it; explain concisely with status='needs_user' and actions=[]."
        )
    if zoomed:
        lines.append(
            f"ZOOM ACTIVE: Showing magnified close-up of desktop sub-region ({capture_region.left},{capture_region.top}) "
            f"{capture_region.width}x{capture_region.height}. "
            "Annotation/click coordinates 0..1000 map strictly to THIS zoomed image. "
            "(If you need a wider/different area, zoom_region uses full-desktop 0..1000 coords, or emit reset_zoom.)"
        )
    if window.ui_elements:
        # Convert interactive UIA centers to normalized [0..1000] relative to current capture_region
        # (skip static Text=50020 controls here; they remain on window.ui_elements for annotation snapping)
        hints: list[str] = []
        denom_x = max(1, capture_region.width - 1)
        denom_y = max(1, capture_region.height - 1)
        for el in window.ui_elements:
            if len(hints) >= 30:
                break
            ctype = int(el.get("type", 0) or 0)
            if ctype == 50020:
                continue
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
                    tag = UIA_CONTROL_TYPE_NAMES.get(ctype, "")
                    prefix = f"[{tag}] " if tag else ""
                    hints.append(f"{prefix}{clean_name}@({nx},{ny})")
        if hints:
            lines.append("Interactive UI elements (normalized 0..1000): " + " | ".join(hints))

    if previous_goal and previous_goal.strip().lower() != goal.strip().lower():
        lines.append(
            "Previous goal before live redirect (background context only — the current Goal above "
            f"supersedes it; do NOT resume abandoned tasks): {previous_goal}"
        )

    if active_overlay_notes:
        lines.append(
            "Currently visible on your screen overlay (excluded from screenshot — use replace=true or clear_annotations to update/remove):\n"
            + "\n".join(f"- {n}" for n in active_overlay_notes[-8:])
        )

    if session_memory:
        lines.append(
            "Recent session memory (earlier background context only — always address the current Goal above):\n"
            + "\n".join(f"- {m}" for m in session_memory[-6:])
        )

    if recent_history:
        lines.append("Recent steps:\n" + "\n".join(f"- {h}" for h in recent_history[-8:]))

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
