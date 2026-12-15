"""UIA-backed annotation grounding so overlay highlights snap to real UI controls or stay cleanly general."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Sequence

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
    if re.search(rf"\b{re.escape(q_phrase)}\b", el_clean):
        return 0.90
    if len(el_clean) >= 3 and re.search(rf"\b{re.escape(el_clean)}\b", q_phrase):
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
    if w < 10 or h < 10:
        return False
    desktop_area = max(1, desktop.width * desktop.height)
    if (w * h) > int(desktop_area * 0.18):
        return False
    # Allow wide thin bars (browser address bars, search inputs, email rows, single lines of text)
    thin_bar_max_h = max(120, int(desktop.height * 0.14))
    if h <= thin_bar_max_h and w <= int(desktop.width * 0.92):
        return True
    max_w = max(240, int(desktop.width * 0.48))
    max_h = max(140, int(desktop.height * 0.30))
    return w <= max_w and h <= max_h


def _point_to_rect_distance(px: float, py: float, rect: tuple[int, int, int, int]) -> float:
    left, top, right, bottom = rect
    dx = max(left - px, 0.0, px - right)
    dy = max(top - py, 0.0, py - bottom)
    return math.hypot(dx, dy)


def _rect_visible_in_region(rect: tuple[int, int, int, int], region: ScreenRegion) -> bool:
    """Return True if a control's center and majority area lie inside `region` (avoids zoomed clamping)."""
    left, top, right, bottom = rect
    cx = (left + right) / 2.0
    cy = (top + bottom) / 2.0
    if not (region.left <= cx < region.right and region.top <= cy < region.bottom):
        return False
    ix1 = max(left, region.left)
    iy1 = max(top, region.top)
    ix2 = min(right, region.right)
    iy2 = min(bottom, region.bottom)
    if ix2 <= ix1 or iy2 <= iy1:
        return False
    vis_area = (ix2 - ix1) * (iy2 - iy1)
    total_area = max(1, (right - left) * (bottom - top))
    return (vis_area / total_area) >= 0.60


def _is_compatible_with_drawn_box(
    rect: tuple[int, int, int, int],
    drawn_box_size: tuple[int, int] | None,
    score: float | None,
) -> bool:
    """Prevent collapsing a large deliberate area BOX onto a tiny unrelated nested sub-control."""
    if drawn_box_size is None:
        return True
    box_w, box_h = drawn_box_size
    rect_w = rect[2] - rect[0]
    rect_h = rect[3] - rect[1]
    # Unlabeled/generic large box is an intentional general region highlight
    if score is None and ((box_w >= 240 and box_h >= 120) or (box_w * box_h >= 24000)):
        return False
    return not (
        box_w >= 200
        and box_h >= 100
        and rect_w < box_w * 0.28
        and rect_h < box_h * 0.40
        and (score is None or score < 0.95)
    )


def _find_best_uia_rect(
    ann: AnnotationSpec,
    ax: int,
    ay: int,
    mapper: CoordinateMapper,
    window: WindowContext,
    point_element_info_provider: Callable[[int, int], dict[str, object] | None] | None,
    points_element_info_provider: Callable[[Sequence[tuple[int, int]]], list[dict[str, object] | None]] | None = None,
    drawn_box_size: tuple[int, int] | None = None,
) -> tuple[int, int, int, int] | None:
    """Locate a high-confidence UIA bounding rect for an annotation, or None if unverified."""
    desktop = mapper.virtual_desktop
    capture = mapper.capture_region
    has_label = bool(_meaningful_tokens(ann.text))
    max_named_dist = max(220.0, capture.width * 0.075)
    max_unnamed_dist = max(44.0, capture.width * 0.015)

    # If the model intentionally drew a large unlabeled area box, keep it as a general region highlight
    if (
        drawn_box_size is not None
        and not has_label
        and ((drawn_box_size[0] >= 240 and drawn_box_size[1] >= 120) or (drawn_box_size[0] * drawn_box_size[1] >= 24000))
    ):
        return None

    best_rect: tuple[int, int, int, int] | None = None
    best_rank: tuple[float, float, float] | None = None

    for el in window.ui_elements:
        rect = _parse_rect(el.get("rect"))
        if rect is None or not _is_reasonable_control_rect(rect, desktop):
            continue
        if not _rect_visible_in_region(rect, capture):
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
            if not _is_compatible_with_drawn_box(rect, drawn_box_size, score):
                continue
            # Prefer higher label match score, then closer distance, then tighter control
            rank = (-score, edge_dist, area)
        else:
            if edge_dist > max_unnamed_dist:
                continue
            if not _is_compatible_with_drawn_box(rect, drawn_box_size, None):
                continue
            # Prefer direct containment (edge_dist == 0), then tightest rect, then closest center
            rank = (edge_dist, area if edge_dist == 0 else center_dist, area)

        if best_rank is None or rank < best_rank:
            best_rank = rank
            best_rect = rect

    if best_rect is not None:
        return best_rect

    # Fallback: live UIA ElementFromPoint probe (covers taskbar, background windows, menus, deep DOMs)
    if points_element_info_provider is None and point_element_info_provider is None:
        return None

    probe_pts: list[tuple[int, int]] = [(ax, ay)]
    if has_label:
        # Probe a small cardinal ring around (ax, ay) to recover slightly jittered labeled VLM targets
        step = max(24, min(72, int(capture.width * 0.014)))
        for dx, dy in ((-step, 0), (step, 0), (0, -step), (0, step)):
            px_p = max(capture.left, min(capture.right - 1, ax + dx))
            py_p = max(capture.top, min(capture.bottom - 1, ay + dy))
            if (px_p, py_p) not in probe_pts:
                probe_pts.append((px_p, py_p))

    probed_infos: list[dict[str, object] | None]
    if points_element_info_provider is not None:
        try:
            probed_infos = list(points_element_info_provider(probe_pts))
        except Exception:
            probed_infos = []
    else:
        probed_infos = []
        assert point_element_info_provider is not None
        for pt_idx, (px_p, py_p) in enumerate(probe_pts):
            try:
                info = point_element_info_provider(px_p, py_p)
            except Exception:
                info = None
            probed_infos.append(info)
            # Short-circuit if center probe already gave a strong valid match
            if pt_idx == 0 and isinstance(info, dict):
                rect0 = _parse_rect(info.get("rect"))
                ctype0 = info.get("type")
                name0 = str(info.get("name", "") or "").strip()
                if (
                    rect0 is not None
                    and _is_reasonable_control_rect(rect0, desktop)
                    and _rect_visible_in_region(rect0, capture)
                    and not (isinstance(ctype0, int) and ctype0 in _CONTAINER_CONTROL_TYPES)
                ):
                    if not has_label:
                        if _is_compatible_with_drawn_box(rect0, drawn_box_size, None):
                            return rect0
                        return None
                    if name0:
                        sc0 = _label_match_score(ann.text, name0)
                        if sc0 is not None and sc0 >= 0.5 and _is_compatible_with_drawn_box(rect0, drawn_box_size, sc0):
                            return rect0

    best_probe_rect: tuple[int, int, int, int] | None = None
    best_probe_rank: tuple[float, float, float] | None = None
    for idx, info in enumerate(probed_infos):
        if not isinstance(info, dict):
            continue
        rect = _parse_rect(info.get("rect"))
        ctype = info.get("type")
        el_name = str(info.get("name", "") or "").strip()
        if (
            rect is None
            or not _is_reasonable_control_rect(rect, desktop)
            or not _rect_visible_in_region(rect, capture)
            or (isinstance(ctype, int) and ctype in _CONTAINER_CONTROL_TYPES)
        ):
            continue
        if has_label:
            # Never snap a labeled annotation onto an unnamed UIA leaf!
            if not el_name:
                continue
            score = _label_match_score(ann.text, el_name)
            if score is None or score < 0.5:
                continue
            if not _is_compatible_with_drawn_box(rect, drawn_box_size, score):
                continue
            edge_dist = _point_to_rect_distance(ax, ay, rect)
            area = float((rect[2] - rect[0]) * (rect[3] - rect[1]))
            rank = (-score, edge_dist, area)
        else:
            if idx > 0:
                continue
            if not _is_compatible_with_drawn_box(rect, drawn_box_size, None):
                continue
            area = float((rect[2] - rect[0]) * (rect[3] - rect[1]))
            rank = (0.0, 0.0, area)

        if best_probe_rank is None or rank < best_probe_rank:
            best_probe_rank = rank
            best_probe_rect = rect

    return best_probe_rect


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
    points_element_info_provider: Callable[[Sequence[tuple[int, int]]], list[dict[str, object] | None]] | None = None,
) -> list[AnnotationSpec]:
    """Snap VLM annotations to real UIA control bounds when confident, or keep as general highlights."""
    if not specs:
        return []

    refined: list[AnnotationSpec] = []
    cap = mapper.capture_region
    pad = 5

    for ann in specs:
        if (
            ann.kind
            in {
                AnnotationKind.RIPPLE,
                AnnotationKind.TEXT,
                AnnotationKind.LINE,
                AnnotationKind.FREEHAND,
            }
            or ann.precise
        ):
            refined.append(ann)
            continue

        px, py = mapper.norm_to_screen(ann.x, ann.y)
        drawn_box_size: tuple[int, int] | None = None
        if ann.kind == AnnotationKind.BOX and ann.x2 is not None and ann.y2 is not None:
            px2, py2 = mapper.norm_to_screen(ann.x2, ann.y2)
            ax, ay = (px + px2) // 2, (py + py2) // 2
            drawn_box_size = (abs(px2 - px), abs(py2 - py))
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
            points_element_info_provider=points_element_info_provider,
            drawn_box_size=drawn_box_size,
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
