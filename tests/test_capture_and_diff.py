"""Live Windows screen capture, perceptual frame diffing, scaling, and RAM-wipe privacy tests."""

from __future__ import annotations

import time

from PIL import Image

from local_skydive.config import VisionConfig
from local_skydive.vision.capture import ScreenStream, compute_thumbnail, frame_diff_score


def test_frame_diff_score_accuracy() -> None:
    black = Image.new("RGB", (320, 180), color=(0, 0, 0))
    white = Image.new("RGB", (320, 180), color=(255, 255, 255))
    t_black = compute_thumbnail(black)
    t_white = compute_thumbnail(white)

    assert frame_diff_score(None, t_black) == 1.0
    assert frame_diff_score(t_black, t_black) == 0.0
    assert frame_diff_score(t_black, t_white) > 0.99


def test_live_screen_stream_captures_scales_and_wipes_on_stop() -> None:
    stream = ScreenStream(VisionConfig(target_fps=10.0, ring_buffer_size=4), prefer_dxgi=False)
    vdesk = stream.virtual_desktop
    assert vdesk.width > 0 and vdesk.height > 0

    frame = stream.capture_once()
    assert frame.image.mode == "RGB"
    assert frame.image.size == (vdesk.width, vdesk.height)

    data_url, scaled = frame.encode_jpeg_base64(max_width=1920, max_height=1080, quality=80)
    assert data_url.startswith("data:image/jpeg;base64,")
    assert scaled[0] <= 1920 and scaled[1] <= 1080
    assert scaled[0] % 2 == 0 and scaled[1] % 2 == 0

    # Background capture ring buffer populates & wipes completely on stop()
    stream.start()
    time.sleep(0.25)
    latest = stream.latest_frame(max_age_s=1.0)
    assert latest.image.size == (vdesk.width, vdesk.height)

    # Zooming while stream is running must NEVER return a stale pre-zoom frame
    zoomed_mapper = stream.set_zoom_region(850, 850, 1000, 1000)
    zoomed_frame = stream.latest_frame(max_age_s=0.5)
    assert zoomed_frame.region == zoomed_mapper.capture_region
    assert zoomed_frame.image.size == (
        zoomed_mapper.capture_region.width,
        zoomed_mapper.capture_region.height,
    )

    # Resetting zoom must immediately return a full-desktop frame, not the stale zoomed crop
    stream.reset_zoom()
    restored_frame = stream.latest_frame(max_age_s=0.5)
    assert restored_frame.region == vdesk
    assert restored_frame.image.size == (vdesk.width, vdesk.height)

    # wait_for_settle must exit immediately when cancel_check flips True (e.g. human override)
    t0 = time.monotonic()
    stream.wait_for_settle(min_wait_s=0.8, max_wait_s=2.0, cancel_check=lambda: True)
    assert (time.monotonic() - t0) < 0.35

    stream.stop()
    assert len(stream._frames) == 0
    assert stream._last_thumb is None
