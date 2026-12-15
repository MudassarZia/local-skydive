"""General UIA-assisted click retargeting to avoid accidental row checkboxes & hover action icons.

Across modern desktop and web list/table/inbox UIs (email clients, file explorers, cloud drives,
issue trackers, messaging apps), interactive rows (`ListItem`, `DataItem`, `TreeItem`) commonly
place selection `CheckBox` controls along the left edge and quick-action `Button` icons (e.g.
Mark as read, Flag, Pin, Delete, Archive) along the right edge. When the model intends to open
or view a row item, clicking an unintended edge sub-control selects or mutates the row instead
of opening it.

This module inspects UIA element metadata at the planned click point and, when an unintended
nested sub-control inside a wider row container is detected, smoothly shifts the click into the
verified safe interior of the parent row.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from local_skydive.control.window_info import UIA_CONTROL_TYPE_NAMES, UIA_ROW_CONTAINER_TYPES
from local_skydive.models import ScreenRegion
from local_skydive.vision.annotations import _label_match_score, _meaningful_tokens, _parse_rect

UIA_BUTTON = 50000
UIA_CHECKBOX = 50002
UIA_IMAGE = 50006
UIA_TEXT = 50020

_SUBCONTROL_TYPES: frozenset[int] = frozenset({UIA_BUTTON, UIA_CHECKBOX, UIA_IMAGE})

_GENERIC_ROW_SELECT_RE = re.compile(
    r"^(?:select|check|toggle)(?:\s+(?:a|this|the|an))?"
    r"(?:\s+(?:conversation|email|mail|message|row|item|file|folder|thread|record|entry|task|checkbox))?$",
    re.IGNORECASE,
)

_DESC_CHECKBOX_INTENT_RE = re.compile(
    r"\b(?:check\s*box|checkbox|uncheck|tick|untick|toggle|"
    r"check\s+(?:the\s+)?(?:box|item|row|email|message|conversation|file)|"
    r"select\s+(?:a|all|this|the|box|checkbox|row|item|email|message|conversation|file)|"
    r"multi[- ]?select)\b",
    re.IGNORECASE,
)

_GOAL_CHECKBOX_INTENT_RE = re.compile(
    r"\b(?:check\s*box|checkbox|uncheck|tick|untick|multi[- ]?select|"
    r"check\s+(?:the\s+)?box|"
    r"select\s+(?:all|multiple|several|(?:the\s+)?(?:first|top|next|\d+)\s+"
    r"(?:emails?|messages?|conversations?|items?|rows?|files?|folders?)))\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ResolvedClickTarget:
    """Final physical click coordinates and UIA target metadata after safe row retargeting."""

    px: int
    py: int
    element_name: str
    control_type: int
    adjusted: bool = False
    original_element_name: str = ""
    original_control_type: int = 0
    reason: str = ""


def _rect_contains(rect: tuple[int, int, int, int], px: int, py: int, pad: int = 0) -> bool:
    return (rect[0] - pad) <= px <= (rect[2] + pad) and (rect[1] - pad) <= py <= (rect[3] + pad)


def _is_generic_row_select_control(name: str, ctype: int) -> bool:
    clean = " ".join((name or "").split())
    if not clean:
        return ctype == UIA_CHECKBOX
    return bool(_GENERIC_ROW_SELECT_RE.match(clean))


def _user_wants_subcontrol(
    target_description: str,
    goal: str,
    child_name: str,
    ctype: int,
) -> bool:
    """Return True if the model's target_description or user's goal actually intends this sub-control."""
    desc = (target_description or "").strip()
    goal_clean = (goal or "").strip()

    is_selection_ctrl = ctype == UIA_CHECKBOX or _is_generic_row_select_control(child_name, ctype)
    if is_selection_ctrl:
        if desc and _DESC_CHECKBOX_INTENT_RE.search(desc):
            return True
        if goal_clean and _GOAL_CHECKBOX_INTENT_RE.search(goal_clean):
            return True
        # For non-generic checkboxes (e.g. "Dark mode", "Remember me"), check label match
        if not _is_generic_row_select_control(child_name, ctype) and child_name:
            sc = _label_match_score(desc, child_name)
            if sc is not None and sc >= 0.45:
                return True
        return False

    # Button / Image sub-control (e.g. "Mark as read", "Delete", "Pin", "Flag", "Star", "Archive")
    if not child_name.strip():
        return False
    if desc:
        sc = _label_match_score(desc, child_name)
        if sc is not None and sc >= 0.45:
            return True
    # Check if every meaningful token of the button name appears in the user's goal
    # (e.g. button "Mark as read" -> tokens ["mark", "read"] matches "mark this email as read"
    #  but does NOT falsely match "read my unread emails").
    child_tokens = _meaningful_tokens(child_name)
    if child_tokens and goal_clean:
        goal_tokens = set(re.findall(r"[a-z0-9]+", goal_clean.lower()))
        if all(tok in goal_tokens for tok in child_tokens):
            return True
    return False


def _find_enclosing_row_in_cache(
    px: int,
    py: int,
    child_w: int,
    ui_elements: Sequence[dict[str, object]],
) -> dict[str, object] | None:
    """Find the tightest cached ListItem/TreeItem/DataItem containing `(px, py)`."""
    best: dict[str, object] | None = None
    best_area: int | None = None
    for el in ui_elements:
        etype = int(el.get("type", 0) or 0)
        if etype not in UIA_ROW_CONTAINER_TYPES:
            continue
        rect = _parse_rect(el.get("rect"))
        if rect is None or not _rect_contains(rect, px, py, pad=2):
            continue
        rw = rect[2] - rect[0]
        if rw <= child_w:
            continue
        area = rw * (rect[3] - rect[1])
        if best_area is None or area < best_area:
            best_area = area
            best = el
    return best


def _find_adjacent_row_body_in_cache(
    child_rect: tuple[int, int, int, int],
    py: int,
    ui_elements: Sequence[dict[str, object]],
) -> dict[str, object] | None:
    """Fallback for flat DOMs where a row selection CheckBox is a sibling to the left of row text."""
    cl, ct, cr, cb = child_rect
    ch = max(16, cb - ct)
    best: dict[str, object] | None = None
    best_dist: float | None = None
    for el in ui_elements:
        etype = int(el.get("type", 0) or 0)
        if etype not in (UIA_ROW_CONTAINER_TYPES | {UIA_TEXT}):
            continue
        rect = _parse_rect(el.get("rect"))
        if rect is None:
            continue
        el_l, el_t, el_r, el_b = rect
        el_w = el_r - el_l
        el_cy = (el_t + el_b) / 2.0
        if el_w < 80:
            continue
        if el_l < cr - 6 or (el_l - cr) > 240:
            continue
        if abs(el_cy - py) > max(24.0, ch * 1.2):
            continue
        dist = max(0, el_l - cr) + abs(el_cy - py)
        if best_dist is None or dist < best_dist:
            best_dist = dist
            best = el
    return best


def _collect_row_subcontrol_rects(
    row_rect: tuple[int, int, int, int],
    child_rect: tuple[int, int, int, int],
    ui_elements: Sequence[dict[str, object]],
) -> list[tuple[int, int, int, int]]:
    """Collect rects of small sub-controls (CheckBox/Button/Image) sitting inside `row_rect`."""
    rl, rt, rr, rb = row_rect
    row_w = max(1, rr - rl)
    avoid: list[tuple[int, int, int, int]] = [child_rect]
    for el in ui_elements:
        etype = int(el.get("type", 0) or 0)
        if etype not in _SUBCONTROL_TYPES:
            continue
        rect = _parse_rect(el.get("rect"))
        if rect is None:
            continue
        cx = (rect[0] + rect[2]) // 2
        cy = (rect[1] + rect[3]) // 2
        w = rect[2] - rect[0]
        if _rect_contains(row_rect, cx, cy) and w <= max(120, int(row_w * 0.35)):
            avoid.append(rect)
    return avoid


def resolve_safe_click_target(
    px: int,
    py: int,
    *,
    target_description: str,
    goal: str = "",
    element_info: dict[str, object] | None = None,
    ui_elements: Sequence[dict[str, object]] = (),
    point_element_info_provider: Callable[[int, int], dict[str, object] | None] | None = None,
    desktop: ScreenRegion | None = None,
) -> ResolvedClickTarget:
    """Retarget accidental clicks on row checkboxes/hover buttons onto the parent row's safe body.

    Returns the original `(px, py)` untouched whenever the user/model intended the sub-control,
    when the control is not nested inside a wider row, or when no safe interior point exists.
    """
    orig_name = str(element_info.get("name", "") or "").strip() if element_info else ""
    orig_type = int(element_info.get("type", 0) or 0) if element_info else 0

    default_res = ResolvedClickTarget(
        px=px,
        py=py,
        element_name=orig_name,
        control_type=orig_type,
        adjusted=False,
    )
    if not element_info:
        return default_res

    # Case A: Click landed directly on a wide row container (ListItem / DataItem / TreeItem)
    # inside its left hover-checkbox gutter or right hover-action gutter (many web/desktop inboxes
    # and file lists only reveal checkboxes/action icons AFTER hover, so UIA still reports the row
    # before the cursor moves there!). Shift cleanly into the safe middle text area unless the user
    # explicitly wants to select/check/flag/delete/archive the item.
    if orig_type in UIA_ROW_CONTAINER_TYPES:
        row_rect = _parse_rect(element_info.get("rect"))
        if row_rect is None:
            return default_res
        rl, rt, rr, rb = row_rect
        row_w = rr - rl
        row_h = rb - rt
        if row_w < 220 or row_h < 16 or row_h > 220:
            return default_res
        left_gutter = min(140, int(row_w * 0.24), max(32, int(max(row_h * 1.15, row_w * 0.11))))
        right_gutter = min(160, int(row_w * 0.26), max(36, int(max(row_h * 1.25, row_w * 0.13))))
        in_left_gutter = (px - rl) < left_gutter
        in_right_gutter = (rr - px) < right_gutter
        if not (in_left_gutter or in_right_gutter):
            return default_res
        if _DESC_CHECKBOX_INTENT_RE.search(target_description or "") or _GOAL_CHECKBOX_INTENT_RE.search(goal or ""):
            return default_res
        if in_right_gutter and re.search(
            r"\b(?:delete|trash|archive|flag|star|pin|mark\s+(?:as\s+)?(?:un)?read|snooze|read\s+icon|unread\s+icon|hover|button|icon)\b",
            f"{target_description} {goal}",
            re.IGNORECASE,
        ):
            return default_res
        avoid_rects = _collect_row_subcontrol_rects(row_rect, (px, py, px + 1, py + 1), ui_elements)
        cand_y = max(rt + 4, min(rb - 4, py if rt <= py <= rb else (rt + rb) // 2))
        candidates: list[tuple[int, int]] = []
        for frac in (0.38, 0.48, 0.30, 0.56):
            cx = int(round(rl + row_w * frac))
            cy = cand_y
            if desktop is not None:
                cx = max(desktop.left, min(desktop.right - 1, cx))
                cy = max(desktop.top, min(desktop.bottom - 1, cy))
            if any(_rect_contains(ar, cx, cy, pad=8) for ar in avoid_rects):
                continue
            if (cx, cy) not in candidates:
                candidates.append((cx, cy))
        if not candidates:
            return default_res
        chosen_pt: tuple[int, int] | None = None
        if point_element_info_provider is not None:
            for cand_x, cand_y in candidates[:3]:
                try:
                    probed = point_element_info_provider(cand_x, cand_y)
                except Exception:
                    probed = None
                if not isinstance(probed, dict):
                    chosen_pt = (cand_x, cand_y)
                    break
                ptype = int(probed.get("type", 0) or 0)
                prect = _parse_rect(probed.get("rect"))
                pw = (prect[2] - prect[0]) if prect is not None else 0
                if ptype == UIA_CHECKBOX:
                    continue
                if ptype in {UIA_BUTTON, UIA_IMAGE} and pw <= max(120, int(row_w * 0.35)):
                    continue
                chosen_pt = (cand_x, cand_y)
                break
        else:
            chosen_pt = candidates[0]
        if chosen_pt is None:
            return default_res
        side = "left selection gutter" if in_left_gutter else "right hover-action gutter"
        row_label = UIA_CONTROL_TYPE_NAMES.get(orig_type, "Row")
        return ResolvedClickTarget(
            px=chosen_pt[0],
            py=chosen_pt[1],
            element_name=orig_name,
            control_type=orig_type,
            adjusted=True,
            original_element_name=orig_name,
            original_control_type=orig_type,
            reason=(
                f"Shifted {row_label} click out of {side} "
                f"({px},{py}) -> ({chosen_pt[0]},{chosen_pt[1]})"
            ),
        )

    # Case B: Click landed on a nested CheckBox / Button / Image sub-control inside a row
    if orig_type not in _SUBCONTROL_TYPES:
        return default_res

    child_rect = _parse_rect(element_info.get("rect"))
    if child_rect is None:
        return default_res
    child_w = child_rect[2] - child_rect[0]

    # Require either an explicit non-matching target_description or a generic row selection checkbox
    has_desc = bool((target_description or "").strip())
    is_generic_select = _is_generic_row_select_control(orig_name, orig_type)
    if not has_desc and not is_generic_select:
        return default_res

    if _user_wants_subcontrol(target_description, goal, orig_name, orig_type):
        return default_res

    # Locate the enclosing row container (live UIA ancestor first, then cached UIA tree, then sibling)
    container: dict[str, object] | None = None
    raw_container = element_info.get("container")
    if isinstance(raw_container, dict):
        c_type = int(raw_container.get("type", 0) or 0)
        c_rect = _parse_rect(raw_container.get("rect"))
        if c_type in UIA_ROW_CONTAINER_TYPES and c_rect is not None:
            container = raw_container

    if container is None:
        container = _find_enclosing_row_in_cache(px, py, child_w, ui_elements)

    sibling_fallback = False
    if container is None and (orig_type == UIA_CHECKBOX or is_generic_select):
        container = _find_adjacent_row_body_in_cache(child_rect, py, ui_elements)
        sibling_fallback = container is not None

    if container is None:
        return default_res

    row_rect = _parse_rect(container.get("rect"))
    if row_rect is None:
        return default_res
    rl, rt, rr, rb = row_rect
    row_w = rr - rl
    row_h = rb - rt
    if row_h < 12:
        return default_res

    if not sibling_fallback:
        if row_w < max(120, int(child_w * 2.2)):
            return default_res
        if orig_type in {UIA_BUTTON, UIA_IMAGE} and child_w > max(120, int(row_w * 0.35)):
            return default_res

    avoid_rects = _collect_row_subcontrol_rects(row_rect, child_rect, ui_elements)
    cand_y = (rt + rb) // 2
    min_x = rl + min(16, max(4, row_w // 8))
    max_x = rr - min(16, max(4, row_w // 8))
    if max_x <= min_x:
        return default_res

    fractions = (0.45, 0.35, 0.55, 0.62, 0.28) if not sibling_fallback else (0.35, 0.50, 0.22)
    candidates: list[tuple[int, int]] = []
    for frac in fractions:
        cx = max(min_x, min(max_x, int(round(rl + row_w * frac))))
        cy = cand_y
        if desktop is not None:
            cx = max(desktop.left, min(desktop.right - 1, cx))
            cy = max(desktop.top, min(desktop.bottom - 1, cy))
        if any(_rect_contains(ar, cx, cy, pad=8) for ar in avoid_rects):
            continue
        if (cx, cy) not in candidates:
            candidates.append((cx, cy))

    if not candidates:
        return default_res

    row_name = str(container.get("name", "") or "").strip()
    row_type = int(container.get("type", 0) or 0)

    chosen: tuple[int, int] | None = None
    chosen_name = row_name
    chosen_type = row_type

    if point_element_info_provider is not None:
        for cand_x, cand_y in candidates[:3]:
            try:
                probed = point_element_info_provider(cand_x, cand_y)
            except Exception:
                probed = None
            if not isinstance(probed, dict):
                chosen = (cand_x, cand_y)
                break
            ptype = int(probed.get("type", 0) or 0)
            pname = str(probed.get("name", "") or "").strip()
            prect = _parse_rect(probed.get("rect"))
            pw = (prect[2] - prect[0]) if prect is not None else 0
            # Reject candidates that land on another CheckBox or another small mismatched Button
            if ptype == UIA_CHECKBOX:
                continue
            if (
                ptype in {UIA_BUTTON, UIA_IMAGE}
                and pw <= max(120, int(row_w * 0.35))
                and not _user_wants_subcontrol(target_description, goal, pname, ptype)
            ):
                continue
            chosen = (cand_x, cand_y)
            if ptype in UIA_ROW_CONTAINER_TYPES and pname:
                chosen_name = pname
                chosen_type = ptype
            elif row_name:
                chosen_name = row_name
                chosen_type = row_type
            elif pname:
                chosen_name = pname
                chosen_type = ptype
            break
    else:
        chosen = candidates[0]

    if chosen is None:
        return default_res

    orig_type_label = UIA_CONTROL_TYPE_NAMES.get(orig_type, f"type={orig_type}")
    row_type_label = UIA_CONTROL_TYPE_NAMES.get(chosen_type, "Row")
    return ResolvedClickTarget(
        px=chosen[0],
        py=chosen[1],
        element_name=chosen_name,
        control_type=chosen_type,
        adjusted=True,
        original_element_name=orig_name,
        original_control_type=orig_type,
        reason=(
            f"Retargeted click from nested {orig_type_label} {orig_name!r} "
            f"at ({px},{py}) onto {row_type_label} body at ({chosen[0]},{chosen[1]})"
        ),
    )
