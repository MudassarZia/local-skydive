"""Full-desktop transparent, click-through, capture-excluded visual annotation canvas."""

from __future__ import annotations

import math
import time
from collections.abc import Sequence
from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QBrush, QColor, QFont, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import QWidget

from local_skydive.config import ThemeConfig
from local_skydive.models import AnnotationKind, AnnotationSpec, ScreenRegion
from local_skydive.overlay.win32_window import (
    ScreenMapping,
    _pick_screen_mapping,
    exclude_window_from_capture,
    make_window_click_through,
    physical_to_logical_point,
)
from local_skydive.vision.coordinates import CoordinateMapper


@dataclass
class _ActiveAnnotation:
    kind: AnnotationKind
    x: float  # Canvas-local pixels
    y: float
    x2: float | None
    y2: float | None
    radius: float
    text: str
    color: QColor
    created_at: float
    duration_s: float
    precise: bool = False


class SkydiveOverlayCanvas(QWidget):
    """Click-through transparent PySide6 canvas spanning the entire desktop (e.g. 5120x2160).

    Renders Skydive-style animated circles, boxes, arrows, callout labels, spotlights,
    click ripples, and a subtle active-session edge aura.
    """

    def __init__(
        self,
        desktop_region: ScreenRegion,
        theme: ThemeConfig,
        logical_desktop: ScreenRegion | None = None,
        screen_mappings: Sequence[ScreenMapping] | None = None,
    ) -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        self._desktop = desktop_region
        self._logical_desktop = logical_desktop or desktop_region
        self._screen_mappings = list(screen_mappings) if screen_mappings is not None else None
        self._theme = theme
        self._annotations: list[_ActiveAnnotation] = []
        self._ghost_trail: list[tuple[float, float, float]] = []  # (lx, ly, timestamp)
        self._active_glow: bool = False
        self._win32_applied: bool = False

        self.setGeometry(
            self._logical_desktop.left,
            self._logical_desktop.top,
            self._logical_desktop.width,
            self._logical_desktop.height,
        )

        self._timer = QTimer(self)
        self._timer.setInterval(16)  # ~60 FPS smooth animations
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        if not self._win32_applied:
            hwnd = int(self.winId())
            exclude_window_from_capture(hwnd)
            make_window_click_through(hwnd)
            self._win32_applied = True

    def set_theme(self, theme: ThemeConfig) -> None:
        self._theme = theme
        self.update()

    def set_active_glow(self, active: bool) -> None:
        if self._active_glow != active:
            self._active_glow = active
            self.update()

    def clear_annotations(self) -> None:
        self._annotations.clear()
        self._ghost_trail.clear()
        self.update()

    def _ui_scale(self) -> float:
        """Scale stroke widths, radii, and pill text cleanly for 5120x2160 (dpr=1.0) vs 1080p."""
        return max(1.0, min(2.2, self._logical_desktop.height / 1080.0))

    def _screen_to_canvas(self, sx: int, sy: int) -> tuple[float, float]:
        lx, ly = physical_to_logical_point(
            sx,
            sy,
            self._desktop,
            self._logical_desktop,
            screens=self._screen_mappings,
        )
        return lx - self._logical_desktop.left, ly - self._logical_desktop.top

    def update_ghost_cursor(self, screen_x: int, screen_y: int) -> None:
        """Record a synthetic AI cursor glide point to render a glowing Skydive pointer trail."""
        lx, ly = self._screen_to_canvas(screen_x, screen_y)
        self._ghost_trail.append((lx, ly, time.monotonic()))
        if len(self._ghost_trail) > 16:
            self._ghost_trail = self._ghost_trail[-16:]
        self.update()

    def _physical_to_logical_scale_at(self, sx: int, sy: int) -> float:
        """Return exact logical-per-physical pixel ratio on the monitor containing (sx, sy)."""
        if self._screen_mappings:
            chosen = _pick_screen_mapping(sx, sy, self._screen_mappings)
            return chosen.logical.width / max(1, chosen.physical.width)
        return self._logical_desktop.width / max(1, self._desktop.width)

    def add_annotations(self, specs: list[AnnotationSpec], mapper: CoordinateMapper) -> None:
        now = time.monotonic()
        for spec in specs:
            sx, sy = mapper.norm_to_screen(spec.x, spec.y)
            lx, ly = self._screen_to_canvas(sx, sy)
            lx2 = ly2 = None
            if spec.x2 is not None and spec.y2 is not None:
                sx2, sy2 = mapper.norm_to_screen(spec.x2, spec.y2)
                lx2, ly2 = self._screen_to_canvas(sx2, sy2)

            color_hex = spec.color or (
                self._theme.highlight if spec.kind == AnnotationKind.ARROW else self._theme.accent
            )
            qcolor = QColor(color_hex)
            if not qcolor.isValid():
                qcolor = QColor(self._theme.accent)

            if spec.precise:
                phys_to_logi = self._physical_to_logical_scale_at(sx, sy)
                radius_logical = max(12.0, float(spec.radius) * phys_to_logi)
            else:
                radius_logical = float(spec.radius)

            self._annotations.append(
                _ActiveAnnotation(
                    kind=spec.kind,
                    x=lx,
                    y=ly,
                    x2=lx2,
                    y2=ly2,
                    radius=radius_logical,
                    text=spec.text,
                    color=qcolor,
                    created_at=now,
                    duration_s=spec.duration_ms / 1000.0,
                    precise=bool(spec.precise),
                )
            )
        # Keep annotation list bounded
        if len(self._annotations) > 24:
            self._annotations = self._annotations[-24:]
        self.update()

    def _tick(self) -> None:
        now = time.monotonic()
        before_a = len(self._annotations)
        before_g = len(self._ghost_trail)
        self._annotations = [a for a in self._annotations if (now - a.created_at) < a.duration_s]
        self._ghost_trail = [pt for pt in self._ghost_trail if (now - pt[2]) < 0.45]
        if (
            self._annotations
            or self._ghost_trail
            or self._active_glow
            or len(self._annotations) != before_a
            or len(self._ghost_trail) != before_g
        ):
            self.update()

    def paintEvent(self, event) -> None:  # type: ignore[override]
        if not self._annotations and not self._ghost_trail and not self._active_glow:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        now = time.monotonic()
        scale = self._ui_scale()

        # Subtle Skydive active-control perimeter glow
        if self._active_glow:
            pulse = 0.5 + 0.5 * math.sin(now * 4.5)
            aura = QColor(self._theme.accent)
            aura.setAlpha(int(70 + 60 * pulse))
            pen = QPen(aura, 3.0 * scale)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            inset = 1.5 * scale
            painter.drawRect(QRectF(inset, inset, self.width() - 2 * inset, self.height() - 2 * inset))

        # Ghost AI cursor & fading glide trail
        if self._ghost_trail:
            for idx, (gx, gy, ts) in enumerate(self._ghost_trail):
                life = max(0.0, 1.0 - (now - ts) / 0.45)
                if life <= 0.0:
                    continue
                is_head = idx == len(self._ghost_trail) - 1
                dot_col = QColor(self._theme.accent)
                if is_head:
                    glow = QColor(self._theme.accent)
                    glow.setAlpha(int(70 * life))
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QBrush(glow))
                    painter.drawEllipse(QPointF(gx, gy), 14.0 * scale, 14.0 * scale)
                    dot_col.setAlpha(int(230 * life))
                    painter.setPen(QPen(dot_col, 2.2 * scale))
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.drawEllipse(QPointF(gx, gy), 8.0 * scale, 8.0 * scale)
                else:
                    dot_col.setAlpha(int(120 * life))
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QBrush(dot_col))
                    r = (2.2 + 3.0 * life) * scale
                    painter.drawEllipse(QPointF(gx, gy), r, r)

        for ann in self._annotations:
            age = now - ann.created_at
            progress = max(0.0, min(1.0, age / max(0.05, ann.duration_s)))
            # Smooth fade-out in final 25% of lifetime
            fade = 1.0 if progress < 0.75 else max(0.0, 1.0 - (progress - 0.75) / 0.25)
            pulse = 1.0 + 0.06 * math.sin(age * 6.5)
            self._draw_annotation(painter, ann, age, progress, fade, pulse, scale)

        painter.end()

    def _draw_annotation(
        self,
        painter: QPainter,
        ann: _ActiveAnnotation,
        age: float,
        progress: float,
        fade: float,
        pulse: float,
        scale: float = 1.0,
    ) -> None:
        col = QColor(ann.color)
        col.setAlpha(int((235 if ann.precise else 205) * fade))

        if ann.kind == AnnotationKind.SPOTLIGHT:
            # Dim screen outside target circle using EvenOdd path
            path = QPainterPath()
            path.setFillRule(Qt.FillRule.OddEvenFill)
            path.addRect(QRectF(0, 0, self.width(), self.height()))
            if ann.precise:
                r = max(32.0 * scale, ann.radius * 1.15) * pulse
                pen_style = Qt.PenStyle.SolidLine
            else:
                r = max(72.0 * scale, ann.radius * 1.8 * scale) * pulse
                pen_style = Qt.PenStyle.DashLine
            path.addEllipse(QPointF(ann.x, ann.y), r, r)
            dim = QColor(8, 12, 20, int(130 * fade))
            painter.fillPath(path, dim)
            painter.setPen(QPen(col, 2.8 * scale, pen_style, Qt.PenCapStyle.RoundCap))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(QPointF(ann.x, ann.y), r, r)
            if ann.text:
                label_y = ann.y - r - 22.0 * scale
                if label_y < 28.0 * scale:
                    label_y = ann.y + r + 22.0 * scale
                self._draw_label_pill(painter, ann.x, label_y, ann.text, col, fade, scale)
            return

        if ann.kind == AnnotationKind.RIPPLE:
            base_r = ann.radius * scale
            r = base_r * (0.55 + 2.2 * progress)
            ring_col = QColor(ann.color)
            ring_col.setAlpha(int(220 * (1.0 - progress)))
            painter.setPen(QPen(ring_col, 3.0 * scale))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(QPointF(ann.x, ann.y), r, r)
            dot = QColor(ann.color)
            dot.setAlpha(int(180 * (1.0 - progress)))
            painter.setBrush(QBrush(dot))
            painter.drawEllipse(QPointF(ann.x, ann.y), 5.0 * scale, 5.0 * scale)
            return

        if ann.kind == AnnotationKind.CIRCLE:
            if ann.precise:
                # UIA-snapped exact control highlight: crisp solid ring
                r = max(20.0 * scale, ann.radius) * pulse
                glow = QColor(ann.color)
                glow.setAlpha(int(44 * fade))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QBrush(glow))
                painter.drawEllipse(QPointF(ann.x, ann.y), r + 5.0 * scale, r + 5.0 * scale)
                painter.setPen(QPen(col, 3.0 * scale))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawEllipse(QPointF(ann.x, ann.y), r, r)
            else:
                # General region highlight (unverified VLM coordinate): generous soft halo so it
                # clearly indicates an area instead of pretending to pinpoint a small button and missing
                r = max(56.0 * scale, ann.radius * scale) * pulse
                fill = QColor(ann.color)
                fill.setAlpha(int(36 * fade))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QBrush(fill))
                painter.drawEllipse(QPointF(ann.x, ann.y), r, r)
                dash_pen = QPen(col, 2.6 * scale, Qt.PenStyle.DashLine, Qt.PenCapStyle.RoundCap)
                painter.setPen(dash_pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawEllipse(QPointF(ann.x, ann.y), r, r)
            if ann.text:
                label_y = ann.y - r - 22.0 * scale
                if label_y < 28.0 * scale:
                    label_y = ann.y + r + 22.0 * scale
                self._draw_label_pill(painter, ann.x, label_y, ann.text, col, fade, scale)
            return

        if ann.kind == AnnotationKind.BOX:
            if ann.x2 is not None and ann.y2 is not None:
                rx1, rx2 = min(ann.x, ann.x2), max(ann.x, ann.x2)
                ry1, ry2 = min(ann.y, ann.y2), max(ann.y, ann.y2)
                if not ann.precise:
                    # Expand unverified VLM boxes slightly into a forgiving general area highlight
                    pad = 12.0 * scale
                    rx1 -= pad
                    ry1 -= pad
                    rx2 += pad
                    ry2 += pad
                    min_w, min_h = 96.0 * scale, 56.0 * scale
                    if (rx2 - rx1) < min_w:
                        mid_x = (rx1 + rx2) / 2.0
                        rx1, rx2 = mid_x - min_w / 2.0, mid_x + min_w / 2.0
                    if (ry2 - ry1) < min_h:
                        mid_y = (ry1 + ry2) / 2.0
                        ry1, ry2 = mid_y - min_h / 2.0, mid_y + min_h / 2.0
            else:
                half_w = max(72.0 * scale, ann.radius * 1.8 * scale)
                half_h = max(44.0 * scale, ann.radius * 1.1 * scale)
                rx1, ry1 = ann.x - half_w, ann.y - half_h
                rx2, ry2 = ann.x + half_w, ann.y + half_h
            max_w_avail = max(4.0, self.width() - 4.0)
            max_h_avail = max(4.0, self.height() - 4.0)
            bw = max(min(18.0 * scale, max_w_avail), min(max_w_avail, rx2 - rx1))
            bh = max(min(18.0 * scale, max_h_avail), min(max_h_avail, ry2 - ry1))
            bx = max(2.0, min(self.width() - bw - 2.0, rx1))
            by = max(2.0, min(self.height() - bh - 2.0, ry1))
            rect = QRectF(bx, by, bw, bh)
            fill = QColor(ann.color)
            fill.setAlpha(int((32 if ann.precise else 38) * fade))
            pen_style = Qt.PenStyle.SolidLine if ann.precise else Qt.PenStyle.DashLine
            painter.setPen(QPen(col, 2.8 * scale, pen_style, Qt.PenCapStyle.RoundCap))
            painter.setBrush(QBrush(fill))
            corner = 8.0 * scale if ann.precise else 14.0 * scale
            painter.drawRoundedRect(rect, corner, corner)
            if ann.text:
                label_y = rect.top() - 20.0 * scale
                if label_y < 28.0 * scale:
                    label_y = rect.bottom() + 20.0 * scale
                self._draw_label_pill(
                    painter, rect.center().x(), label_y, ann.text, col, fade, scale
                )
            return

        if ann.kind == AnnotationKind.ARROW:
            tx = ann.x2 if ann.x2 is not None else ann.x
            ty = ann.y2 if ann.y2 is not None else ann.y
            sx = ann.x if (ann.x2 is not None and ann.y2 is not None) else (tx - 95.0 * scale)
            sy = ann.y if (ann.x2 is not None and ann.y2 is not None) else (ty - 75.0 * scale)

            angle = math.atan2(ty - sy, tx - sx)
            tip_x, tip_y = tx, ty
            if not ann.precise:
                # Draw a soft general region halo and point to its rim so an unverified arrow
                # gestures cleanly toward the area without poking an adjacent wrong element
                halo_r = 44.0 * scale
                halo_fill = QColor(ann.color)
                halo_fill.setAlpha(int(34 * fade))
                painter.setPen(QPen(col, 2.0 * scale, Qt.PenStyle.DashLine))
                painter.setBrush(QBrush(halo_fill))
                painter.drawEllipse(QPointF(tx, ty), halo_r, halo_r)
                dist = math.hypot(tx - sx, ty - sy)
                if dist > halo_r + 24.0 * scale:
                    tip_x = tx - (halo_r + 4.0 * scale) * math.cos(angle)
                    tip_y = ty - (halo_r + 4.0 * scale) * math.sin(angle)

            pen = QPen(col, 3.4 * scale, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.drawLine(QPointF(sx, sy), QPointF(tip_x, tip_y))

            head_len = 15.0 * scale
            p1 = QPointF(
                tip_x - head_len * math.cos(angle - 0.45),
                tip_y - head_len * math.sin(angle - 0.45),
            )
            p2 = QPointF(
                tip_x - head_len * math.cos(angle + 0.45),
                tip_y - head_len * math.sin(angle + 0.45),
            )
            painter.setBrush(QBrush(col))
            painter.drawPolygon(QPolygonF([QPointF(tip_x, tip_y), p1, p2]))
            if ann.text:
                self._draw_label_pill(painter, sx, sy - 20.0 * scale, ann.text, col, fade, scale)
            return

        if ann.kind == AnnotationKind.LABEL:
            self._draw_label_pill(painter, ann.x, ann.y, ann.text or "Target", col, fade, scale)

    def _draw_label_pill(
        self,
        painter: QPainter,
        cx: float,
        cy: float,
        text: str,
        border_col: QColor,
        fade: float,
        scale: float = 1.0,
    ) -> None:
        font_pt = max(11, int(round(11 * min(1.5, scale))))
        font = QFont("Segoe UI", font_pt, QFont.Weight.DemiBold)
        painter.setFont(font)
        fm = painter.fontMetrics()
        tw = fm.horizontalAdvance(text) + 20.0 * scale
        th = fm.height() + 10.0 * scale
        margin = 12.0 * scale
        x = max(margin, min(self.width() - tw - margin, cx - tw / 2.0))
        y = max(margin, min(self.height() - th - margin, cy - th / 2.0))
        rect = QRectF(x, y, tw, th)

        bg = QColor(self._theme.hud_bg)
        bg.setAlpha(int(232 * fade))
        painter.setPen(QPen(border_col, 1.8 * scale))
        painter.setBrush(QBrush(bg))
        painter.drawRoundedRect(rect, 8.0 * scale, 8.0 * scale)

        txt_col = QColor(self._theme.hud_text)
        txt_col.setAlpha(int(250 * fade))
        painter.setPen(txt_col)
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
