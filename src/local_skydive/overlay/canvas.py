"""Full-desktop transparent, click-through, capture-excluded visual annotation canvas."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QBrush, QColor, QFont, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import QWidget

from local_skydive.config import ThemeConfig
from local_skydive.models import AnnotationKind, AnnotationSpec, ScreenRegion
from local_skydive.overlay.win32_window import (
    exclude_window_from_capture,
    make_window_click_through,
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


class SkydiveOverlayCanvas(QWidget):
    """Click-through transparent PySide6 canvas spanning the entire desktop (e.g. 5120x2160).

    Renders Skydive-style animated circles, boxes, arrows, callout labels, spotlights,
    click ripples, and a subtle active-session edge aura.
    """

    def __init__(self, desktop_region: ScreenRegion, theme: ThemeConfig) -> None:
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
        self._theme = theme
        self._annotations: list[_ActiveAnnotation] = []
        self._active_glow: bool = False
        self._win32_applied: bool = False

        self.setGeometry(
            desktop_region.left,
            desktop_region.top,
            desktop_region.width,
            desktop_region.height,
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
        self.update()

    def add_annotations(self, specs: list[AnnotationSpec], mapper: CoordinateMapper) -> None:
        now = time.monotonic()
        for spec in specs:
            sx, sy = mapper.norm_to_screen(spec.x, spec.y)
            lx = float(sx - self._desktop.left)
            ly = float(sy - self._desktop.top)
            lx2 = ly2 = None
            if spec.x2 is not None and spec.y2 is not None:
                sx2, sy2 = mapper.norm_to_screen(spec.x2, spec.y2)
                lx2 = float(sx2 - self._desktop.left)
                ly2 = float(sy2 - self._desktop.top)

            color_hex = spec.color or (
                self._theme.highlight if spec.kind == AnnotationKind.ARROW else self._theme.accent
            )
            qcolor = QColor(color_hex)
            if not qcolor.isValid():
                qcolor = QColor(self._theme.accent)

            self._annotations.append(
                _ActiveAnnotation(
                    kind=spec.kind,
                    x=lx,
                    y=ly,
                    x2=lx2,
                    y2=ly2,
                    radius=float(spec.radius),
                    text=spec.text,
                    color=qcolor,
                    created_at=now,
                    duration_s=spec.duration_ms / 1000.0,
                )
            )
        # Keep annotation list bounded
        if len(self._annotations) > 24:
            self._annotations = self._annotations[-24:]
        self.update()

    def _tick(self) -> None:
        now = time.monotonic()
        before = len(self._annotations)
        self._annotations = [a for a in self._annotations if (now - a.created_at) < a.duration_s]
        if self._annotations or self._active_glow or len(self._annotations) != before:
            self.update()

    def paintEvent(self, event) -> None:  # type: ignore[override]
        if not self._annotations and not self._active_glow:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        now = time.monotonic()

        # Subtle Skydive active-control perimeter glow
        if self._active_glow:
            pulse = 0.5 + 0.5 * math.sin(now * 4.5)
            aura = QColor(self._theme.accent)
            aura.setAlpha(int(70 + 60 * pulse))
            pen = QPen(aura, 4)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(QRectF(2, 2, self.width() - 4, self.height() - 4))

        for ann in self._annotations:
            age = now - ann.created_at
            progress = max(0.0, min(1.0, age / max(0.05, ann.duration_s)))
            # Smooth fade-out in final 25% of lifetime
            fade = 1.0 if progress < 0.75 else max(0.0, 1.0 - (progress - 0.75) / 0.25)
            pulse = 1.0 + 0.08 * math.sin(age * 7.0)
            self._draw_annotation(painter, ann, age, progress, fade, pulse)

        painter.end()

    def _draw_annotation(
        self,
        painter: QPainter,
        ann: _ActiveAnnotation,
        age: float,
        progress: float,
        fade: float,
        pulse: float,
    ) -> None:
        col = QColor(ann.color)
        col.setAlpha(int(235 * fade))

        if ann.kind == AnnotationKind.SPOTLIGHT:
            # Dim screen outside target circle using EvenOdd path
            path = QPainterPath()
            path.setFillRule(Qt.FillRule.OddEvenFill)
            path.addRect(QRectF(0, 0, self.width(), self.height()))
            r = max(48.0, ann.radius * 2.2) * pulse
            path.addEllipse(QPointF(ann.x, ann.y), r, r)
            dim = QColor(8, 12, 20, int(135 * fade))
            painter.fillPath(path, dim)
            painter.setPen(QPen(col, 3.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(QPointF(ann.x, ann.y), r, r)
            if ann.text:
                self._draw_label_pill(painter, ann.x, ann.y - r - 24, ann.text, col, fade)
            return

        if ann.kind == AnnotationKind.RIPPLE:
            r = ann.radius * (0.6 + 2.4 * progress)
            ring_col = QColor(ann.color)
            ring_col.setAlpha(int(220 * (1.0 - progress)))
            painter.setPen(QPen(ring_col, 3.5))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(QPointF(ann.x, ann.y), r, r)
            dot = QColor(ann.color)
            dot.setAlpha(int(180 * (1.0 - progress)))
            painter.setBrush(QBrush(dot))
            painter.drawEllipse(QPointF(ann.x, ann.y), 6.0, 6.0)
            return

        if ann.kind == AnnotationKind.CIRCLE:
            r = ann.radius * pulse
            glow = QColor(ann.color)
            glow.setAlpha(int(48 * fade))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(glow))
            painter.drawEllipse(QPointF(ann.x, ann.y), r + 6, r + 6)
            painter.setPen(QPen(col, 3.5))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(QPointF(ann.x, ann.y), r, r)
            if ann.text:
                self._draw_label_pill(painter, ann.x, ann.y - r - 24, ann.text, col, fade)
            return

        if ann.kind == AnnotationKind.BOX:
            if ann.x2 is not None and ann.y2 is not None:
                rx1, rx2 = min(ann.x, ann.x2), max(ann.x, ann.x2)
                ry1, ry2 = min(ann.y, ann.y2), max(ann.y, ann.y2)
            else:
                rx1, ry1 = ann.x - ann.radius * 1.6, ann.y - ann.radius
                rx2, ry2 = ann.x + ann.radius * 1.6, ann.y + ann.radius
            rect = QRectF(rx1, ry1, max(20.0, rx2 - rx1), max(20.0, ry2 - ry1))
            fill = QColor(ann.color)
            fill.setAlpha(int(34 * fade))
            painter.setPen(QPen(col, 3.0))
            painter.setBrush(QBrush(fill))
            painter.drawRoundedRect(rect, 10.0, 10.0)
            if ann.text:
                self._draw_label_pill(painter, rect.center().x(), rect.top() - 22, ann.text, col, fade)
            return

        if ann.kind == AnnotationKind.ARROW:
            tx = ann.x2 if ann.x2 is not None else ann.x
            ty = ann.y2 if ann.y2 is not None else ann.y
            sx = ann.x if (ann.x2 is not None and ann.y2 is not None) else (tx - 95.0)
            sy = ann.y if (ann.x2 is not None and ann.y2 is not None) else (ty - 75.0)

            pen = QPen(col, 4.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.drawLine(QPointF(sx, sy), QPointF(tx, ty))

            angle = math.atan2(ty - sy, tx - sx)
            head_len = 18.0
            p1 = QPointF(tx - head_len * math.cos(angle - 0.45), ty - head_len * math.sin(angle - 0.45))
            p2 = QPointF(tx - head_len * math.cos(angle + 0.45), ty - head_len * math.sin(angle + 0.45))
            painter.setBrush(QBrush(col))
            painter.drawPolygon(QPolygonF([QPointF(tx, ty), p1, p2]))
            if ann.text:
                self._draw_label_pill(painter, sx, sy - 20, ann.text, col, fade)
            return

        if ann.kind == AnnotationKind.LABEL:
            self._draw_label_pill(painter, ann.x, ann.y, ann.text or "Target", col, fade)

    def _draw_label_pill(
        self, painter: QPainter, cx: float, cy: float, text: str, border_col: QColor, fade: float
    ) -> None:
        font = QFont("Segoe UI", 11, QFont.Weight.DemiBold)
        painter.setFont(font)
        fm = painter.fontMetrics()
        tw = fm.horizontalAdvance(text) + 22
        th = fm.height() + 12
        x = max(12.0, min(self.width() - tw - 12.0, cx - tw / 2.0))
        y = max(12.0, min(self.height() - th - 12.0, cy - th / 2.0))
        rect = QRectF(x, y, tw, th)

        bg = QColor(self._theme.hud_bg)
        bg.setAlpha(int(232 * fade))
        painter.setPen(QPen(border_col, 2.0))
        painter.setBrush(QBrush(bg))
        painter.drawRoundedRect(rect, 9.0, 9.0)

        txt_col = QColor(self._theme.hud_text)
        txt_col.setAlpha(int(250 * fade))
        painter.setPen(txt_col)
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
