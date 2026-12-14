"""Unit tests for ultrawide 5120x2160, zoom-crop, multi-monitor, and Win32 coordinate mapping."""

from __future__ import annotations

import pytest

from local_skydive.models import ScreenRegion
from local_skydive.vision.coordinates import CoordinateMapper, compute_scaled_dimensions


def test_ultrawide_5k2k_boundaries_and_center() -> None:
    mapper = CoordinateMapper.full_screen(5120, 2160)
    assert mapper.norm_to_screen(0, 0) == (0, 0)
    assert mapper.norm_to_screen(1000, 1000) == (5119, 2159)
    assert mapper.norm_to_screen(500, 500) == (2560, 1080)
    # Out-of-range coordinates must clamp cleanly without raising
    assert mapper.norm_to_screen(-50, 1200) == (0, 2159)


def test_win32_virtual_desktop_normalization_including_negative_origin() -> None:
    vdesk = ScreenRegion(left=-1920, top=0, width=7040, height=2160)
    mapper = CoordinateMapper(virtual_desktop=vdesk, capture_region=vdesk)
    assert mapper.screen_to_win32_absolute(-1920, 0) == (0, 0)
    assert mapper.screen_to_win32_absolute(5119, 2159) == (65535, 65535)
    # Out of bounds clamps cleanly
    assert mapper.screen_to_win32_absolute(-5000, 9999) == (0, 65535)


def test_zoom_region_maps_back_to_exact_desktop_pixels() -> None:
    mapper = CoordinateMapper.full_screen(5120, 2160)
    # Zoom into right-half, bottom-half quadrant [500..1000, 500..1000]
    zoomed = mapper.zoomed(500, 500, 1000, 1000)
    assert zoomed.capture_region.left == 2560
    assert zoomed.capture_region.top == 1080
    assert zoomed.capture_region.right == 5119

    # Top-left of zoomed view maps to (2560, 1080); center maps near (3839, 1619)
    assert zoomed.norm_to_screen(0, 0) == (2560, 1080)
    cx, cy = zoomed.norm_to_screen(500, 500)
    assert 3838 <= cx <= 3841
    assert 1618 <= cy <= 1621

    # Roundtrip screen_to_norm inside zoom region
    nx, ny = zoomed.screen_to_norm(cx, cy)
    assert abs(nx - 500.0) < 1.0
    assert abs(ny - 500.0) < 1.0

    # Reset zoom restores full desktop
    restored = zoomed.reset_zoom()
    assert restored.capture_region == mapper.virtual_desktop


def test_inverted_and_tiny_zoom_region_clamped_safely() -> None:
    mapper = CoordinateMapper.full_screen(5120, 2160)
    # Inverted rectangle (x1 > x2, y1 > y2) and tiny 1px box
    zoomed = mapper.zoomed(999, 999, 998, 998)
    assert zoomed.capture_region.width >= 128
    assert zoomed.capture_region.height >= 128
    assert zoomed.capture_region.right <= 5120
    assert zoomed.capture_region.bottom <= 2160


def test_compute_scaled_dimensions_preserves_21_9_aspect_and_even_dims() -> None:
    assert compute_scaled_dimensions(5120, 2160, 1920, 1080) == (1920, 810)
    # Never upscales smaller zoomed crops
    assert compute_scaled_dimensions(640, 480, 1920, 1080) == (640, 480)
    with pytest.raises(ValueError):
        compute_scaled_dimensions(0, 100, 1920, 1080)
