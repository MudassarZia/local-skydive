"""Continuous RAM-only Windows desktop capture stream with frame diffing and zoom cropping.

Design invariants:
- Never persists raw frames to disk (privacy parity with OpenAI Skydive).
- Captures continuously in a background thread into a bounded ring buffer.
- Computes fast perceptual diff scores so the orchestrator knows when the UI has settled
  after an action instead of blindly sleeping for long fixed intervals.
- Supports optional DXGI Desktop Duplication (`dxcam`) with rock-solid `mss` fallback.
"""

from __future__ import annotations

import base64
import io
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

import mss
import numpy as np
from PIL import Image

from local_skydive.config import VisionConfig
from local_skydive.models import ScreenRegion
from local_skydive.vision.coordinates import CoordinateMapper, compute_scaled_dimensions

try:
    import dxcam  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - optional dependency
    dxcam = None


@dataclass(frozen=True)
class CapturedFrame:
    """One in-memory frame snapshot with timing and diff metadata."""

    timestamp: float
    image: Image.Image  # RGB, full capture region (or cropped)
    region: ScreenRegion
    virtual_desktop: ScreenRegion
    change_score: float  # Mean absolute normalized diff vs previous frame [0.0..1.0]
    thumbnail: np.ndarray  # Small grayscale float32 thumbnail for ultra-fast diffing

    def encode_jpeg_base64(
        self, max_width: int = 1920, max_height: int = 1080, quality: int = 82
    ) -> tuple[str, tuple[int, int]]:
        """Encode frame to aspect-preserved JPEG data URL string in RAM.

        For zoomed sub-regions with tiny native text (e.g. 9px taskbar clock on 5120x2160),
        gently upscales small crops (up to 2x, capped at 1280px) so ViT patches resolve tiny digits clearly.
        Normalized [0..1000] coordinates remain invariant to output image scale.
        """
        w, h = self.image.size
        is_zoomed = self.region != self.virtual_desktop
        if is_zoomed and max(w, h) < 960:
            scale = min(2.0, 1280.0 / max(1, w), 1080.0 / max(1, h), max_width / max(1, w), max_height / max(1, h))
            out_w = max(2, int(round(w * scale)) & ~1)
            out_h = max(2, int(round(h * scale)) & ~1)
            resample = Image.Resampling.LANCZOS
        else:
            out_w, out_h = compute_scaled_dimensions(w, h, max_width, max_height)
            # BILINEAR downscaling on 5120x2160 is ~5x faster than LANCZOS (~12ms vs ~70ms) with crisp UI legibility
            resample = Image.Resampling.BILINEAR
        img = self.image if (out_w == w and out_h == h) else self.image.resize((out_w, out_h), resample)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=False)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/jpeg;base64,{b64}", (out_w, out_h)


def compute_thumbnail(image: Image.Image, size: tuple[int, int] = (160, 90)) -> np.ndarray:
    """Compute a small normalized grayscale numpy array for O(1ms) perceptual diffing."""
    small = image.convert("L").resize(size, Image.Resampling.BILINEAR)
    return np.asarray(small, dtype=np.float32) / 255.0


def frame_diff_score(prev_thumb: np.ndarray | None, curr_thumb: np.ndarray) -> float:
    """Return mean absolute difference in [0.0..1.0] between two frame thumbnails."""
    if prev_thumb is None or prev_thumb.shape != curr_thumb.shape:
        return 1.0
    return float(np.mean(np.abs(curr_thumb - prev_thumb)))


class ScreenStream:
    """Continuous RAM-only desktop capture stream.

    Maintains a bounded ring buffer of recent frames, supports dynamic zoom regions
    (e.g. cropping a 5120x2160 monitor cleanly to a 1:1 sub-region), and exposes
    `wait_for_settle()` so the agent reacts immediately as soon as the UI stops changing.
    """

    def __init__(self, config: VisionConfig | None = None, prefer_dxgi: bool = True) -> None:
        self.config = config or VisionConfig()
        self._prefer_dxgi = prefer_dxgi and (dxcam is not None)
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._frames: deque[CapturedFrame] = deque(maxlen=self.config.ring_buffer_size)
        self._last_thumb: np.ndarray | None = None
        self._virtual_desktop: ScreenRegion = self._probe_virtual_desktop()
        self._mapper: CoordinateMapper = CoordinateMapper(
            virtual_desktop=self._virtual_desktop,
            capture_region=self._virtual_desktop,
        )
        self._backend_name: str = "mss"
        self._capture_error: str | None = None

    @staticmethod
    def _probe_virtual_desktop() -> ScreenRegion:
        with mss.MSS() as sct:
            mon = sct.monitors[0]  # Full virtual desktop across all displays
            return ScreenRegion(
                left=int(mon["left"]),
                top=int(mon["top"]),
                width=max(1, int(mon["width"])),
                height=max(1, int(mon["height"])),
            )

    @property
    def virtual_desktop(self) -> ScreenRegion:
        return self._virtual_desktop

    @property
    def mapper(self) -> CoordinateMapper:
        with self._lock:
            return self._mapper

    @property
    def backend_name(self) -> str:
        return self._backend_name

    @property
    def last_error(self) -> str | None:
        return self._capture_error

    def set_zoom_region(self, x1: float, y1: float, x2: float, y2: float) -> CoordinateMapper:
        """Zoom future captures into the specified normalized [0..1000] rectangle."""
        with self._lock:
            self._mapper = self._mapper.zoomed(x1, y1, x2, y2)
            # Drop stale pre-zoom frames immediately so latest_frame() never returns mismatched geometry
            self._frames.clear()
            self._last_thumb = None
            return self._mapper

    def reset_zoom(self) -> CoordinateMapper:
        """Return to capturing the full virtual desktop."""
        with self._lock:
            changed = self._mapper.capture_region != self._virtual_desktop
            self._mapper = self._mapper.reset_zoom()
            if changed:
                self._frames.clear()
                self._last_thumb = None
            return self._mapper

    def capture_once(self, region: ScreenRegion | None = None) -> CapturedFrame:
        """Synchronously capture one frame from the desktop (works even if stream isn't started)."""
        with self._lock:
            target = region or self._mapper.capture_region
            vdesk = self._virtual_desktop

        with mss.MSS() as sct:
            raw = sct.grab(
                {
                    "left": target.left,
                    "top": target.top,
                    "width": target.width,
                    "height": target.height,
                }
            )
            img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

        thumb = compute_thumbnail(img)
        with self._lock:
            diff = frame_diff_score(self._last_thumb, thumb)
            frame = CapturedFrame(
                timestamp=time.monotonic(),
                image=img,
                region=target,
                virtual_desktop=vdesk,
                change_score=diff,
                thumbnail=thumb,
            )
            # Only append to the live ring buffer if target still matches the active capture region
            if target == self._mapper.capture_region:
                self._last_thumb = thumb
                self._frames.append(frame)
            return frame

    def start(self) -> None:
        """Start continuous background capture loop."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop, name="skydive-screen-stream", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        """Stop background capture and wipe volatile RAM ring buffer (privacy)."""
        self._stop_event.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=2.0)
        with self._lock:
            self._frames.clear()
            self._last_thumb = None
            self._thread = None

    def latest_frame(self, max_age_s: float = 0.5) -> CapturedFrame:
        """Return the freshest frame matching the active capture region, or capture immediately."""
        with self._lock:
            active_region = self._mapper.capture_region
            if self._frames:
                f = self._frames[-1]
                if f.region == active_region and (time.monotonic() - f.timestamp) <= max_age_s:
                    return f
        return self.capture_once()

    def wait_for_settle(
        self,
        min_wait_s: float = 0.05,
        max_wait_s: float | None = None,
        diff_threshold: float | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> CapturedFrame:
        """Wait briefly until the screen stops visibly animating after an action, then return fresh frame."""
        max_wait = self.config.settle_wait_max_s if max_wait_s is None else max_wait_s
        thresh = self.config.settle_diff_threshold if diff_threshold is None else diff_threshold

        start_t = time.monotonic()
        if min_wait_s > 0:
            end_min = start_t + min_wait_s
            while time.monotonic() < end_min:
                if self._stop_event.is_set() or (cancel_check and cancel_check()):
                    return self.latest_frame()
                time.sleep(min(0.015, max(0.0, end_min - time.monotonic())))

        last_seen_ts = 0.0
        while (time.monotonic() - start_t) < max_wait:
            if self._stop_event.is_set() or (cancel_check and cancel_check()):
                return self.latest_frame()
            frame = self.latest_frame(max_age_s=0.10)
            if frame.timestamp != last_seen_ts:
                last_seen_ts = frame.timestamp
                if frame.timestamp >= start_t + max(0.0, min_wait_s * 0.5) and frame.change_score <= thresh:
                    return frame
            time.sleep(0.025)
        return self.latest_frame(max_age_s=0.08)

    def _run_loop(self) -> None:
        interval = 1.0 / max(1.0, self.config.target_fps)
        camera = None
        if self._prefer_dxgi and dxcam is not None:
            try:
                camera = dxcam.create(output_color="RGB")
                self._backend_name = "dxgi"
            except Exception:
                camera = None
                self._backend_name = "mss"

        sct = mss.MSS()
        try:
            while not self._stop_event.is_set():
                t0 = time.monotonic()
                try:
                    with self._lock:
                        target = self._mapper.capture_region
                        vdesk = self._virtual_desktop

                    img: Image.Image | None = None
                    if camera is not None and target == vdesk and vdesk.left == 0 and vdesk.top == 0:
                        arr = camera.grab()
                        if arr is not None:
                            img = Image.fromarray(arr)

                    if img is None:
                        raw = sct.grab(
                            {
                                "left": target.left,
                                "top": target.top,
                                "width": target.width,
                                "height": target.height,
                            }
                        )
                        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

                    thumb = compute_thumbnail(img)
                    with self._lock:
                        # Discard frames if zoom/reset changed active region while grab was in flight
                        if target == self._mapper.capture_region:
                            diff = frame_diff_score(self._last_thumb, thumb)
                            self._last_thumb = thumb
                            self._frames.append(
                                CapturedFrame(
                                    timestamp=time.monotonic(),
                                    image=img,
                                    region=target,
                                    virtual_desktop=vdesk,
                                    change_score=diff,
                                    thumbnail=thumb,
                                )
                            )
                        self._capture_error = None
                except Exception as exc:
                    self._capture_error = str(exc)

                elapsed = time.monotonic() - t0
                sleep_s = interval - elapsed
                if sleep_s > 0:
                    self._stop_event.wait(sleep_s)
        finally:
            sct.close()
            if camera is not None:
                try:
                    del camera
                except Exception:
                    pass
