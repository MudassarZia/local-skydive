"""Unit tests for UIA-backed annotation grounding and general-highlight fallbacks."""

from __future__ import annotations

from local_skydive.models import AnnotationKind, AnnotationSpec, WindowContext
from local_skydive.vision.annotations import refine_annotations
from local_skydive.vision.coordinates import CoordinateMapper


def test_snaps_slightly_offset_annotations_to_exact_uia_control_rects() -> None:
    mapper = CoordinateMapper.full_screen(5120, 2160)
    win = WindowContext(
        hwnd=1,
        pid=100,
        process_name="explorer.exe",
        title="Desktop",
        ui_elements=[
            {"name": "Start", "type": 50000, "cx": 2494, "cy": 2136, "rect": (2472, 2112, 2517, 2160)},
            {"name": "Search", "type": 50004, "cx": 2000, "cy": 427, "rect": (1333, 373, 2667, 480)},
            {"name": "Cancel", "type": 50000, "cx": 3000, "cy": 1000, "rect": (2940, 980, 3060, 1020)},
            # Oversized container pane that must NEVER be snapped onto
            {"name": "Main Pane", "type": 50033, "cx": 2560, "cy": 1080, "rect": (0, 0, 5120, 2160)},
        ],
    )

    # 1. Slightly misaligned Circle labeled "Start" snaps tightly onto real Start button center
    raw_start = AnnotationSpec(kind=AnnotationKind.CIRCLE, x=495, y=975, text="Start Button")
    snapped_start = refine_annotations([raw_start], mapper, win)[0]
    assert snapped_start.precise is True
    assert snapped_start.kind == AnnotationKind.CIRCLE
    sx, sy = mapper.norm_to_screen(snapped_start.x, snapped_start.y)
    assert abs(sx - 2494) <= 6
    assert abs(sy - 2136) <= 6

    # 2. Wide Search bar (1334x107 on 5K2K) labeled "Search box" snaps cleanly to a precise BOX
    raw_search = AnnotationSpec(kind=AnnotationKind.CIRCLE, x=380, y=210, text="Search box")
    snapped_search = refine_annotations([raw_search], mapper, win)[0]
    assert snapped_search.precise is True
    assert snapped_search.kind == AnnotationKind.BOX
    assert snapped_search.x2 is not None and snapped_search.y2 is not None
    x1, y1 = mapper.norm_to_screen(snapped_search.x, snapped_search.y)
    x2, y2 = mapper.norm_to_screen(snapped_search.x2, snapped_search.y2)
    assert abs(x1 - 1328) <= 8
    assert abs(x2 - 2672) <= 8
    assert abs(y1 - 368) <= 8
    assert abs(y2 - 485) <= 8

    # 3. Mismatched label ("Send" landing right on "Cancel") must NOT snap to wrong button!
    raw_mismatch = AnnotationSpec(kind=AnnotationKind.BOX, x=580, y=455, x2=595, y2=475, text="Send")
    unmatched = refine_annotations([raw_mismatch], mapper, win)[0]
    assert unmatched.precise is False
    assert unmatched.x == 580.0

    # 4. Giant container pane is ignored; annotation stays general (precise=False)
    raw_pane = AnnotationSpec(kind=AnnotationKind.BOX, x=400, y=400, x2=600, y2=600, text="Main Pane")
    unmatched_pane = refine_annotations([raw_pane], mapper, win)[0]
    assert unmatched_pane.precise is False


def test_point_provider_fallback_arrow_edge_snap_spotlight_and_ripple_passthrough() -> None:
    mapper = CoordinateMapper.full_screen(5120, 2160)
    empty_win = WindowContext(hwnd=2, pid=200, process_name="chrome.exe", title="Chrome")

    def fake_point_info(_px: int, _py: int) -> dict[str, object]:
        return {
            "name": "Clock 5:04 PM",
            "type": 50000,
            "cx": 5041,
            "cy": 2136,
            "rect": (5006, 2112, 5076, 2160),
        }

    # Arrow pointing from (4800, 1950) toward Clock snaps its tip cleanly to the Clock rect edge
    ax1, ay1 = mapper.screen_to_norm(4800, 1950)
    ax2, ay2 = mapper.screen_to_norm(5030, 2130)
    arrow = AnnotationSpec(kind=AnnotationKind.ARROW, x=ax1, y=ay1, x2=ax2, y2=ay2, text="Clock")
    snapped_arrow = refine_annotations(
        [arrow], mapper, empty_win, point_element_info_provider=fake_point_info
    )[0]
    assert snapped_arrow.precise is True
    assert snapped_arrow.kind == AnnotationKind.ARROW
    tx, ty = mapper.norm_to_screen(snapped_arrow.x2 or 0, snapped_arrow.y2 or 0)
    assert 4995 <= tx <= 5085
    assert 2100 <= ty <= 2160

    # Spotlight snaps center onto matched Clock element
    spot = AnnotationSpec(kind=AnnotationKind.SPOTLIGHT, x=ax2, y=ay2, text="Clock")
    snapped_spot = refine_annotations(
        [spot], mapper, empty_win, point_element_info_provider=fake_point_info
    )[0]
    assert snapped_spot.precise is True
    sx, sy = mapper.norm_to_screen(snapped_spot.x, snapped_spot.y)
    assert abs(sx - 5041) <= 6
    assert abs(sy - 2136) <= 6

    # Point probe with mismatched label ("Volume" when probe returns "Clock") rejects snap!
    wrong_label = AnnotationSpec(kind=AnnotationKind.CIRCLE, x=ax2, y=ay2, text="Volume")
    rejected = refine_annotations(
        [wrong_label], mapper, empty_win, point_element_info_provider=fake_point_info
    )[0]
    assert rejected.precise is False

    # Ripple is always passed through unchanged
    ripple = AnnotationSpec(kind=AnnotationKind.RIPPLE, x=500, y=500)
    out_ripple = refine_annotations(
        [ripple], mapper, empty_win, point_element_info_provider=fake_point_info
    )[0]
    assert out_ripple == ripple
