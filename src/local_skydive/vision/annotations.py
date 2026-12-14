"""UIA-backed annotation grounding so overlay highlights snap to real UI controls or stay cleanly general."""

from __future__ import annotations

import math
import re
from collections.abc import Callable

from local_skydive.models import AnnotationKind, AnnotationSpec, ScreenRegion, WindowContext
from local_skydive.vision.coordinates import CoordinateMapper

_GENERIC_ANNOTATION_WORDS: frozenset[str] = frozenset(
    {
        "click",
        "tap",
        "press",
        "select",
        "open",
        "here",
        "this",
        "the",
        "a",
        "an",
        "button",
        "icon",
        "link",
        "field",
        "box",
        "input",
        "tab",
        "menu",
        "item",
        "target",
        "area",
        "region",
        "step",
        "1",
        "2",
        "3",
    }
)

# Container control types that span whole panes/documents and should NOT be snapped onto
_CONTAINER_CONTROL_TYPES: frozenset[int] = frozenset({50030, 50032, 50033})


def _meaningful_tokens(text: str) -> list[str]:
    tokens = re.findall(r"[a-z0-9]+", (text or "").lower())
    return [t for t in tokens if t not in _GENERIC_ANNOTATION_WORDS and len(t) >= 2]


def _label_match_score(ann_text: str, element_name: str) -> float | None:
    """Return [0..1] compatibility score between annotation label and UIA name, or None if label is generic."""
    q_tokens = _meaningful_tokens(ann_text)
    if not q_tokens:
        return None
    el_clean = " ".join((element_name or "").lower().split())
    if not el_clean:
        return 0.0
    q_phrase = " ".join(q_tokens)
    if q_phrase == el_clean:
        return 1.0
    if q_phrase in el_clean or el_clean in q_phrase:
        return 0.85
    el_tokens = set(re.findall(r"[a-z0-9]+", el_clean))
    overlap = sum(1 for t in q_tokens if t in el_tokens)
    if overlap == 0:
        return 0.0
    return 0.5 + 0.35 * (overlap / len(q_tokens))


def _parse_rect(raw: object) -> tuple[int, int, int, int] | None:
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        try:
            left, top, right, bottom = int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3])
            if right > left and bottom > top:
                return (left, top, right, bottom)
        except (TypeError, ValueError):
            return None
    return None


def _is_reasonable_control_rect(rect: tuple[int, int, int, int], desktop: ScreenRegion) -> bool:
    left, top, right, bottom = rect
    w = right - left
    h = bottom - top
    max_w = max(240, int(desktop.width * 0.42))
    max_h = max(120, int(desktop.height * 0.28))
    max_area = int(desktop.width * desktop.height * 0.15)
    return 10 <= w <= max_w and 10 <= h <= max_h and (w * h) <= max_area


def _point_to_rect_distance(px: float, py: float, rect: tuple[int, int, int, int]) -> float:
    left, top, right, bottom = rect
    dx = max(left - px, 0.0, px - right)
    dy = max(top - py, 0.0, py - bottom)
    return math.hypot(dx, dy)


def _rect_intersects_region(rect: tuple[int, int, int, int], region: ScreenRegion) -> bool:
    left, top, right, bottom = rect
    return right > region.left and left < region.right and bottom > region.top and top < region.bottom


def _find_best_uia_rect(
    ann: AnnotationSpec,
    ax: int,
    ay: int,
    mapper: CoordinateMapper,
    window: WindowContext,
    point_element_info_provider: Callable[[int, int], dict[str, object] | None] | None,
) -> tuple[int, int, int, int] | None:
    """Locate a high-confidence UIA bounding rect for an annotation, or None if unverified."""
    desktop = mapper.virtual_desktop
    capture = mapper.capture_region
    has_label = bool(_meaningful_tokens(ann.text))
    max_named_dist = max(200.0, capture.width * 0.065)
    max_unnamed_dist = max(44.0, capture.width * 0.015)

    best_rect: tuple[int, int, int, int] | None = None
    best_rank: tuple[float, float, float] | None = None

    for el in window.ui_elements:
        rect = _parse_rect(el.get("rect"))
        if rect is None or not _is_reasonable_control_rect(rect, desktop):
            continue
        if not _rect_intersects_region(rect, capture):
            continue
        ctype = el.get("type")
        if isinstance(ctype, int) and ctype in _CONTAINER_CONTROL_TYPES:
            continue

        el_name = str(el.get("name", "") or "")
        score = _label_match_score(ann.text, el_name)
        edge_dist = _point_to_rect_distance(ax, ay, rect)
        cx = (rect[0] + rect[2]) / 2.0
        cy = (rect[1] + rect[3]) / 2.0
        center_dist = math.hypot(ax - cx, ay - cy)
        area = float((rect[2] - rect[0]) * (rect[3] - rect[1]))

        if has_label:
            if score is None or score < 0.5:
                continue
            if center_dist > max_named_dist and edge_dist > max_named_dist * 0.75:
                continue
            # Prefer higher label match score, then closer distance, then tighter control
            rank = (-score, edge_dist, area)
        else:
            if edge_dist > max_unnamed_dist:
                continue
            # Prefer direct containment (edge_dist == 0), then tightest rect, then closest center
            rank = (edge_dist, area if edge_dist == 0 else center_dist, area)

        if best_rank is None or rank < best_rank:
            best_rank = rank
            best_rect = rect

    if best_rect is not None:
        return best_rect

    # Fallback: live UIA ElementFromPoint probe (covers taskbar, background windows, menus)
    if point_element_info_provider is not None:
        try:
            info = point_element_info_provider(ax, ay)
        except Exception:
            info = None
        if isinstance(info, dict):
            rect = _parse_rect(info.get("rect"))
            ctype = info.get("type")
            el_name = str(info.get("name", "") or "")
            if (
                rect is not None
                and _is_reasonable_control_rect(rect, desktop)
                and _rect_intersects_region(rect, capture)
                and not (isinstance(ctype, int) and ctype in _CONTAINER_CONTROL_TYPES)
            ):
                if has_label and el_name:
                    score = _label_match_score(ann.text, el_name)
                    if score is not None and score < 0.5:
                        return None
                return rect

    return None


def _nearest_point_on_rect(
    sx: float, sy: float, rect: tuple[int, int, int, int]
) -> tuple[float, float]:
    left, top, right, bottom = rect
    cx = max(float(left), min(float(right), sx))
    cy = max(float(top), min(float(bottom), sy))
    # If tail is inside rect, snap to center
    if left < sx < right and top < sy < bottom:
        return (left + right) / 2.0, (top + bottom) / 2.0
    return cx, cy


def refine_annotations(
    specs: list[AnnotationSpec],
    mapper: CoordinateMapper,
    window: WindowContext,
    *,
    point_element_info_provider: Callable[[int, int], dict[str, object] | None] | None = None,
) -> list[AnnotationSpec]:
    """Snap VLM annotations to real UIA control bounds when confident, or keep as general highlights."""
    if not specs:
        return []

    refined: list[AnnotationSpec] = []
    cap = mapper.capture_region
    pad = 5

    for ann in specs:
        if ann.kind == AnnotationKind.RIPPLE or ann.precise:
            refined.append(ann)
            continue

        px, py = mapper.norm_to_screen(ann.x, ann.y)
        if ann.kind == AnnotationKind.BOX and ann.x2 is not None and ann.y2 is not None:
            px2, py2 = mapper.norm_to_screen(ann.x2, ann.y2)
            ax, ay = (px + px2) // 2, (py + py2) // 2
        elif ann.kind == AnnotationKind.ARROW and ann.x2 is not None and ann.y2 is not None:
            ax, ay = mapper.norm_to_screen(ann.x2, ann.y2)
        else:
            ax, ay = px, py

        snapped = _find_best_uia_rect(
            ann,
            ax,
            ay,
            mapper,
            window,
            point_element_info_provider,
        )
        if snapped is None:
            refined.append(ann)
            continue

        left, top, right, bottom = snapped
        pl = max(cap.left, left - pad)
        pt = max(cap.top, top - pad)
        pr = min(cap.right - 1, right + pad)
        pb = min(cap.bottom - 1, bottom + pad)
        if pr <= pl or pb <= pt:
            refined.append(ann)
            continue

        w = right - left
        h = bottom - top

        if ann.kind == AnnotationKind.BOX:
            nx1, ny1 = mapper.screen_to_norm(pl, pt)
            nx2, ny2 = mapper.screen_to_norm(pr, pb)
            refined.append(
                ann.model_copy(
                    update={"x": nx1, "y": ny1, "x2": nx2, "y2": ny2, "precise": True}
                )
            )
            continue

        if ann.kind == AnnotationKind.CIRCLE:
            # Wide controls (search bars, text inputs, menu rows) frame much cleaner as exact rounded boxes
            if w > h * 2.2 and w > 90:
                nx1, ny1 = mapper.screen_to_norm(pl, pt)
                nx2, ny2 = mapper.screen_to_norm(pr, pb)
                refined.append(
                    ann.model_copy(
                        update={
                            "kind": AnnotationKind.BOX,
                            "x": nx1,
                            "y": ny1,
                            "x2": nx2,
                            "y2": ny2,
                            "precise": True,
                        }
                    )
                )
            else:
                cx = (left + right) // 2
                cy = (top + bottom) // 2
                nx, ny = mapper.screen_to_norm(cx, cy)
                rad = max(18.0, min(140.0, math.hypot(w, h) * 0.56))
                refined.append(
                    ann.model_copy(update={"x": nx, "y": ny, "radius": rad, "precise": True})
                )
            continue

        if ann.kind == AnnotationKind.ARROW:
            if ann.x2 is not None and ann.y2 is not None:
                tx, ty = _nearest_point_on_rect(px, py, (pl, pt, pr, pb))
                nx2, ny2 = mapper.screen_to_norm(int(round(tx)), int(round(ty)))
                refined.append(ann.model_copy(update={"x2": nx2, "y2": ny2, "precise": True}))
            else:
                cx = (left + right) // 2
                cy = (top + bottom) // 2
                nx, ny = mapper.screen_to_norm(cx, cy)
                refined.append(ann.model_copy(update={"x": nx, "y": ny, "precise": True}))
            continue

        if ann.kind == AnnotationKind.SPOTLIGHT:
            cx = (left + right) // 2
            cy = (top + bottom) // 2
            nx, ny = mapper.screen_to_norm(cx, cy)
            rad = max(24.0, min(140.0, math.hypot(w, h) * 0.6))
            refined.append(
                ann.model_copy(update={"x": nx, "y": ny, "radius": rad, "precise": True})
            )
            continue

        if ann.kind == AnnotationKind.LABEL:
            cx = (left + right) // 2
            nx, ny = mapper.screen_to_norm(cx, pt)
            refined.append(ann.model_copy(update={"x": nx, "y": ny, "precise": True}))
            continue

        refined.append(ann)

    return refined
