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


def test_wide_bars_text_snapping_word_boundaries_unnamed_leaves_large_box_zoom_and_ring_probe() -> None:
    from local_skydive.agent.prompts import build_observation_user_message
    from local_skydive.models import ScreenRegion

    mapper = CoordinateMapper.full_screen(5120, 2160)
    win = WindowContext(
        hwnd=3,
        pid=300,
        process_name="chrome.exe",
        title="Chrome",
        ui_elements=[
            # 1. Wide thin browser address bar (73% of 5120px width, 112px tall)
            {
                "name": "Address and search bar",
                "type": 50004,
                "cx": 2440,
                "cy": 232,
                "rect": (560, 176, 4320, 288),
            },
            # 2. Static UIA Text element (type 50020) for accurate text highlighting
            {
                "name": "Pro Plan: $19/month - Unlimited local models",
                "type": 50020,
                "cx": 820,
                "cy": 500,
                "rect": (320, 480, 1320, 520),
            },
            # 3. Short buttons ("OK", "No") that must NEVER false-match "Outlook" or "Notepad"!
            {"name": "OK", "type": 50000, "cx": 2000, "cy": 1000, "rect": (1960, 980, 2040, 1020)},
            {"name": "No", "type": 50000, "cx": 2100, "cy": 1000, "rect": (2060, 980, 2140, 1020)},
            # 4. Tiny control sitting in the middle of a large area box
            {"name": "Tiny Toggle", "type": 50002, "cx": 3200, "cy": 1200, "rect": (3185, 1185, 3215, 1215)},
        ],
    )

    # Wide browser Address Bar snaps cleanly with precise=True!
    addr_ann = AnnotationSpec(kind=AnnotationKind.BOX, x=110, y=40, x2=850, y2=75, text="Address and search bar")
    snapped_addr = refine_annotations([addr_ann], mapper, win)[0]
    assert snapped_addr.precise is True
    x1, y1 = mapper.norm_to_screen(snapped_addr.x, snapped_addr.y)
    x2, y2 = mapper.norm_to_screen(snapped_addr.x2 or 0, snapped_addr.y2 or 0)
    assert abs(x1 - 555) <= 8 and abs(x2 - 4325) <= 8
    assert abs(y1 - 171) <= 8 and abs(y2 - 293) <= 8

    # Static UIA Text element snaps cleanly, while prompt interactive hints skip type=50020
    text_ann = AnnotationSpec(kind=AnnotationKind.BOX, x=60, y=220, x2=280, y2=245, text="Pro Plan")
    snapped_text = refine_annotations([text_ann], mapper, win)[0]
    assert snapped_text.precise is True
    msg = build_observation_user_message(
        goal="Highlight Pro Plan",
        image_data_url="data:image/jpeg;base64,AA==",
        image_size=(1920, 810),
        capture_region=mapper.capture_region,
        virtual_desktop=mapper.virtual_desktop,
        window=win,
        step_index=1,
        recent_history=[],
    )
    prompt_text = str(msg["content"][0]["text"])  # type: ignore[index]
    assert "Address and search bar@" in prompt_text
    assert "Pro Plan: $19/month" not in prompt_text

    # Whole-word matching prevents "Outlook" -> "OK" and "Notepad" -> "No" false snaps
    outlook_ann = AnnotationSpec(kind=AnnotationKind.CIRCLE, x=390, y=463, text="Outlook")
    notepad_ann = AnnotationSpec(kind=AnnotationKind.CIRCLE, x=410, y=463, text="Notepad")
    assert refine_annotations([outlook_ann], mapper, win)[0].precise is False
    assert refine_annotations([notepad_ann], mapper, win)[0].precise is False

    # Unnamed UIA leaf from ElementFromPoint must NOT snap a labeled annotation
    def unnamed_provider(_x: int, _y: int) -> dict[str, object]:
        return {"name": "", "type": 50006, "cx": 2500, "cy": 1500, "rect": (2460, 1470, 2540, 1530)}

    labeled_miss = AnnotationSpec(kind=AnnotationKind.CIRCLE, x=488, y=694, text="Compose")
    assert (
        refine_annotations(
            [labeled_miss], mapper, WindowContext(), point_element_info_provider=unnamed_provider
        )[0].precise
        is False
    )

    # Large deliberate unlabeled general BOX must NOT collapse onto tiny 30x30 control at its center
    large_area = AnnotationSpec(kind=AnnotationKind.BOX, x=550, y=480, x2=700, y2=630, text="This area")
    kept_area = refine_annotations([large_area], mapper, win)[0]
    assert kept_area.precise is False
    assert kept_area.x == 550.0 and kept_area.x2 == 700.0

    # Zoomed crop: control whose center is outside the zoomed capture_region must NOT clamp & mark precise=True
    zoomed_mapper = CoordinateMapper(
        virtual_desktop=ScreenRegion(left=0, top=0, width=5120, height=2160),
        capture_region=ScreenRegion(left=2000, top=1000, width=600, height=400),
    )
    edge_win = WindowContext(
        hwnd=4,
        pid=400,
        process_name="chrome.exe",
        title="Chrome",
        ui_elements=[
            {"name": "Submit", "type": 50000, "cx": 2660, "cy": 1130, "rect": (2560, 1100, 2760, 1160)},
        ],
    )
    edge_ann = AnnotationSpec(kind=AnnotationKind.CIRCLE, x=950, y=325, text="Submit")
    assert refine_annotations([edge_ann], zoomed_mapper, edge_win)[0].precise is False

    # Cardinal ring probe recovers a labeled target missed by 45px (even if center lands on neighbor "Cancel")
    def neighbor_probe(px: int, py: int) -> dict[str, object] | None:
        if 2400 <= px <= 2480 and 1000 <= py <= 1040:
            return {"name": "Cancel", "type": 50000, "cx": 2440, "cy": 1020, "rect": (2400, 1000, 2480, 1040)}
        if 2500 <= px <= 2580 and 1000 <= py <= 1040:
            return {"name": "Send", "type": 50000, "cx": 2540, "cy": 1020, "rect": (2500, 1000, 2580, 1040)}
        return None

    ax, ay = mapper.screen_to_norm(2460, 1020)  # Landed on "Cancel", 40px left of "Send"
    send_ann = AnnotationSpec(kind=AnnotationKind.CIRCLE, x=ax, y=ay, text="Send")
    recovered = refine_annotations(
        [send_ann], mapper, WindowContext(), point_element_info_provider=neighbor_probe
    )[0]
    assert recovered.precise is True
    rx, ry = mapper.norm_to_screen(recovered.x, recovered.y)
    assert abs(rx - 2540) <= 6 and abs(ry - 1020) <= 6

