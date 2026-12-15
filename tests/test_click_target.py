"""Unit tests for general UIA-assisted row click retargeting (checkboxes, hover icons, gutters)."""

from __future__ import annotations

from local_skydive.models import ScreenRegion
from local_skydive.vision.click_target import (
    UIA_BUTTON,
    UIA_CHECKBOX,
    resolve_safe_click_target,
)


def test_retargets_accidental_row_checkbox_and_hover_button_to_safe_row_body() -> None:
    desktop = ScreenRegion(left=0, top=0, width=1920, height=1080)
    row_container = {
        "name": "Andrew - Skydive demo follow up",
        "type": 50007,  # ListItem
        "cx": 700,
        "cy": 320,
        "rect": (300, 290, 1100, 350),
    }

    # 1. Click landed on left-edge row selection CheckBox -> retargeted into safe row interior!
    checkbox_info = {
        "name": "Select conversation",
        "type": UIA_CHECKBOX,
        "cx": 325,
        "cy": 320,
        "rect": (312, 308, 338, 332),
        "container": row_container,
    }
    res = resolve_safe_click_target(
        325,
        320,
        target_description="Unread email from Andrew",
        goal="Open and read Andrew's email",
        element_info=checkbox_info,
        desktop=desktop,
    )
    assert res.adjusted is True
    assert 480 <= res.px <= 850
    assert res.py == 320
    assert res.control_type == 50007
    assert "Andrew" in res.element_name

    # 2. Click landed on right-edge hover Button ("Mark as read") while user asked to read email -> retargeted!
    mark_read_btn = {
        "name": "Mark as read",
        "type": UIA_BUTTON,
        "cx": 1060,
        "cy": 320,
        "rect": (1044, 304, 1076, 336),
        "container": row_container,
    }
    res_btn = resolve_safe_click_target(
        1060,
        320,
        target_description="Email from Andrew",
        goal="Read my unread emails",
        element_info=mark_read_btn,
        desktop=desktop,
    )
    assert res_btn.adjusted is True
    assert res_btn.px < 950

    # 3. When user explicitly asks to "select the first email" or "mark this email as read", DO NOT retarget!
    res_want_select = resolve_safe_click_target(
        325,
        320,
        target_description="Select checkbox for email",
        goal="Select the first email",
        element_info=checkbox_info,
        desktop=desktop,
    )
    assert res_want_select.adjusted is False
    assert (res_want_select.px, res_want_select.py) == (325, 320)

    res_want_mark = resolve_safe_click_target(
        1060,
        320,
        target_description="Mark as read button",
        goal="Mark this email as read",
        element_info=mark_read_btn,
        desktop=desktop,
    )
    assert res_want_mark.adjusted is False
    assert (res_want_mark.px, res_want_mark.py) == (1060, 320)


def test_shifts_wide_list_row_clicks_out_of_hover_gutters_and_handles_flat_sibling_checkbox() -> None:
    desktop = ScreenRegion(left=0, top=0, width=1920, height=1080)

    # 1. Wide ListItem clicked in left hover-checkbox gutter (before hover reveals checkbox) -> shifted inward!
    wide_row = {
        "name": "GitHub - Pull request merged",
        "type": 50007,
        "cx": 700,
        "cy": 400,
        "rect": (300, 370, 1100, 430),
    }
    res_left_gutter = resolve_safe_click_target(
        318,  # 18px from left edge (where hover checkbox pops in!)
        400,
        target_description="GitHub email",
        goal="Open the GitHub email",
        element_info=wide_row,
        desktop=desktop,
    )
    assert res_left_gutter.adjusted is True
    assert 500 <= res_left_gutter.px <= 760

    # Right hover-action gutter also shifted inward when opening row
    res_right_gutter = resolve_safe_click_target(
        1080,  # 20px from right edge (where Delete/Archive/Flag hover icons appear!)
        400,
        target_description="GitHub email",
        goal="Read the GitHub email",
        element_info=wide_row,
        desktop=desktop,
    )
    assert res_right_gutter.adjusted is True
    assert 500 <= res_right_gutter.px <= 760

    # Center click on wide row is already safe -> untouched!
    res_center = resolve_safe_click_target(
        620,
        400,
        target_description="GitHub email",
        goal="Open the GitHub email",
        element_info=wide_row,
        desktop=desktop,
    )
    assert res_center.adjusted is False

    # 2. Flat DOM fallback: sibling CheckBox immediately left of row Text in ui_elements cache
    sibling_cb = {
        "name": "Select",
        "type": UIA_CHECKBOX,
        "cx": 320,
        "cy": 500,
        "rect": (308, 488, 332, 512),
    }
    cached_elements = [
        sibling_cb,
        {"name": "Quarterly Roadmap Document", "type": 50020, "cx": 560, "cy": 500, "rect": (360, 484, 760, 516)},
    ]
    res_sibling = resolve_safe_click_target(
        320,
        500,
        target_description="Quarterly Roadmap Document",
        goal="Open Quarterly Roadmap Document",
        element_info=sibling_cb,
        ui_elements=cached_elements,
        desktop=desktop,
    )
    assert res_sibling.adjusted is True
    assert res_sibling.px >= 360

    # 3. Standalone settings checkbox ("Remember me") with no enclosing row -> untouched!
    standalone_cb = {
        "name": "Remember me",
        "type": UIA_CHECKBOX,
        "cx": 500,
        "cy": 600,
        "rect": (488, 588, 512, 612),
    }
    res_standalone = resolve_safe_click_target(
        500,
        600,
        target_description="Remember me",
        goal="Check Remember me",
        element_info=standalone_cb,
        desktop=desktop,
    )
    assert res_standalone.adjusted is False


def test_right_gutter_unread_goal_and_hidpi_5k2k_left_gutter_retargeting() -> None:
    # 1. Goal mentioning "unread emails" must NOT disable right-gutter hover-icon protection!
    desktop_1080 = ScreenRegion(left=0, top=0, width=1920, height=1080)
    wide_row = {
        "name": "Andrew - Unread follow up",
        "type": 50007,
        "cx": 700,
        "cy": 400,
        "rect": (300, 370, 1100, 430),
    }
    res_unread = resolve_safe_click_target(
        1080,
        400,
        target_description="Unread email from Andrew",
        goal="Read my unread emails",
        element_info=wide_row,
        desktop=desktop_1080,
    )
    assert res_unread.adjusted is True
    assert 500 <= res_unread.px <= 760

    # 2. Explicit "mark as unread" intent STILL stays on the right gutter hover icon!
    res_mark_unread = resolve_safe_click_target(
        1080,
        400,
        target_description="Mark as unread",
        goal="Mark Andrew's email as unread",
        element_info=wide_row,
        desktop=desktop_1080,
    )
    assert res_mark_unread.adjusted is False

    # 3. 5120x2160 HiDPI email row (row_h=96): left avatar/checkbox gutter scales beyond 56px!
    desktop_5k2k = ScreenRegion(left=0, top=0, width=5120, height=2160)
    hidpi_row = {
        "name": "Andrew - Skydive follow up",
        "type": 50007,
        "cx": 1200,
        "cy": 500,
        "rect": (400, 452, 2000, 548),
    }
    res_hidpi = resolve_safe_click_target(
        468,  # +68px from left edge (sender avatar/checkbox at 200% DPI)
        500,
        target_description="Email from Andrew",
        goal="Open email from Andrew",
        element_info=hidpi_row,
        desktop=desktop_5k2k,
    )
    assert res_hidpi.adjusted is True
    assert res_hidpi.px >= 850

