"""Exact coordinate mapping between normalized VLM space [0..1000], zoom crops, and Win32 pixels."""

from __future__ import annotations

from dataclasses import dataclass

from local_skydive.models import ScreenRegion


@dataclass(frozen=True)
class CoordinateMapper:
    """Maps normalized model coordinates [0..1000] into exact virtual-desktop pixels.

    Handles:
    - Ultrawide monitors (e.g. 5120x2160) downscaled for VLM efficiency
    - Active crop-and-zoom inspection regions (maps normalized crop coords back to desktop)
    - Multi-monitor negative-origin virtual desktops
    - Win32 SendInput absolute virtual-desktop coordinate normalization (0..65535)
    """

    virtual_desktop: ScreenRegion
    capture_region: ScreenRegion

    @classmethod
    def full_screen(cls, width: int, height: int, left: int = 0, top: int = 0) -> CoordinateMapper:
        reg = ScreenRegion(left=left, top=top, width=width, height=height)
        return cls(virtual_desktop=reg, capture_region=reg)

    def norm_to_screen(self, nx: float, ny: float) -> tuple[int, int]:
        """Convert normalized [0..1000] coordinates (in current capture/zoom region) to screen pixels."""
        cx = max(0.0, min(1000.0, float(nx))) / 1000.0
        cy = max(0.0, min(1000.0, float(ny))) / 1000.0
        px = self.capture_region.left + round(cx * (self.capture_region.width - 1))
        py = self.capture_region.top + round(cy * (self.capture_region.height - 1))
        px = max(self.virtual_desktop.left, min(self.virtual_desktop.right - 1, px))
        py = max(self.virtual_desktop.top, min(self.virtual_desktop.bottom - 1, py))
        return int(px), int(py)

    def screen_to_norm(self, px: int, py: int) -> tuple[float, float]:
        """Convert absolute screen pixel coordinates back to [0..1000] in current capture region."""
        denom_x = max(1, self.capture_region.width - 1)
        denom_y = max(1, self.capture_region.height - 1)
        nx = ((px - self.capture_region.left) / denom_x) * 1000.0
        ny = ((py - self.capture_region.top) / denom_y) * 1000.0
        return max(0.0, min(1000.0, nx)), max(0.0, min(1000.0, ny))

    def norm_rect_to_screen_region(
        self, x1: float, y1: float, x2: float, y2: float, min_size_px: int = 64
    ) -> ScreenRegion:
        """Convert a normalized box [x1, y1, x2, y2] in [0..1000] into a valid clamped ScreenRegion."""
        ax1, ay1 = self.norm_to_screen(min(x1, x2), min(y1, y2))
        ax2, ay2 = self.norm_to_screen(max(x1, x2), max(y1, y2))
        width = max(min_size_px, ax2 - ax1)
        height = max(min_size_px, ay2 - ay1)

        # Keep inside virtual desktop bounds
        left = max(self.virtual_desktop.left, min(ax1, self.virtual_desktop.right - width))
        top = max(self.virtual_desktop.top, min(ay1, self.virtual_desktop.bottom - height))
        width = min(width, self.virtual_desktop.right - left)
        height = min(height, self.virtual_desktop.bottom - top)
        return ScreenRegion(left=left, top=top, width=max(1, width), height=max(1, height))

    def zoomed(self, x1: float, y1: float, x2: float, y2: float, min_size_px: int = 384) -> CoordinateMapper:
        """Return a new CoordinateMapper focused on the requested sub-region."""
        clamped_min = min(min_size_px, self.virtual_desktop.width, self.virtual_desktop.height)
        sub = self.norm_rect_to_screen_region(x1, y1, x2, y2, min_size_px=max(64, clamped_min))
        return CoordinateMapper(virtual_desktop=self.virtual_desktop, capture_region=sub)

    def reset_zoom(self) -> CoordinateMapper:
        """Return a mapper covering the full virtual desktop."""
        return CoordinateMapper(
            virtual_desktop=self.virtual_desktop,
            capture_region=self.virtual_desktop,
        )

    def screen_to_win32_absolute(self, px: int, py: int) -> tuple[int, int]:
        """Convert screen pixels to Win32 MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK [0..65535]."""
        denom_x = max(1, self.virtual_desktop.width - 1)
        denom_y = max(1, self.virtual_desktop.height - 1)
        rel_x = max(0, min(denom_x, px - self.virtual_desktop.left))
        rel_y = max(0, min(denom_y, py - self.virtual_desktop.top))
        abs_x = round(rel_x * 65535 / denom_x)
        abs_y = round(rel_y * 65535 / denom_y)
        return int(abs_x), int(abs_y)


def compute_scaled_dimensions(
    src_width: int, src_height: int, max_width: int, max_height: int
) -> tuple[int, int]:
    """Aspect-preserving downscale dimensions (never upscales, always even pixel dims)."""
    if src_width <= 0 or src_height <= 0:
        raise ValueError("Source dimensions must be positive")
    scale = min(1.0, max_width / src_width, max_height / src_height)
    out_w = max(2, int(round(src_width * scale)) & ~1)
    out_h = max(2, int(round(src_height * scale)) & ~1)
    return out_w, out_h
