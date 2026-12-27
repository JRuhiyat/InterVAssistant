"""DPI-aware frameless region-snipping overlay for copilot-lite."""

from __future__ import annotations

from typing import Any

from PyQt6.QtCore import QPoint, QRect, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QGuiApplication, QKeyEvent, QMouseEvent, QPainter, QPen
from PyQt6.QtWidgets import QWidget

MIN_SNIP_PIXELS = 10


class SnipOverlay(QWidget):
    """Semi-transparent full-screen overlay for drag-selecting a capture region."""

    region_selected = pyqtSignal(int, int, int, int)
    cancelled = pyqtSignal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._origin: QPoint | None = None
        self._current: QPoint | None = None
        self._dragging = False
        self._emitted = False

        self.setWindowTitle("copilot-lite — Select Region")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setCursor(Qt.CursorShape.CrossCursor)

        virtual_geo = self._compute_virtual_geometry()
        self.setGeometry(virtual_geo)

    @staticmethod
    def _compute_virtual_geometry() -> QRect:
        primary = QGuiApplication.primaryScreen()
        if primary is not None:
            return primary.virtualGeometry()
        rect = QRect()
        for screen in QGuiApplication.screens():
            rect = rect.united(screen.geometry())
        return rect if not rect.isNull() else QRect(0, 0, 1920, 1080)

    def _current_selection_rect(self) -> QRect:
        if self._origin is None or self._current is None:
            return QRect()
        return QRect(self._origin, self._current).normalized()

    def _to_physical_rect(self, local_rect: QRect) -> tuple[int, int, int, int]:
        """Convert a widget-local logical QRect into global physical pixels for mss."""
        global_top_left = self.mapToGlobal(local_rect.topLeft())
        global_center = self.mapToGlobal(local_rect.center())
        screen = QGuiApplication.screenAt(global_center) or QGuiApplication.primaryScreen()
        dpr = float(screen.devicePixelRatio()) if screen is not None else float(self.devicePixelRatioF())

        phys_x = int(round(global_top_left.x() * dpr))
        phys_y = int(round(global_top_left.y() * dpr))
        phys_w = int(round(local_rect.width() * dpr))
        phys_h = int(round(local_rect.height() * dpr))
        return phys_x, phys_y, phys_w, phys_h

    def paintEvent(self, _event: Any) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)

        # Dark translucent backdrop
        painter.fillRect(self.rect(), QColor(0, 0, 0, 115))

        sel = self._current_selection_rect()
        if self._dragging and sel.width() > 0 and sel.height() > 0:
            # Cut clear hole so selected screen content stays sharp
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
            painter.fillRect(sel, Qt.GlobalColor.transparent)
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)

            # Bright border around active selection
            pen = QPen(QColor("#38BDF8"), 2)
            painter.setPen(pen)
            painter.drawRect(sel)

            # Compact dimension pill (physical pixels)
            _px, _py, pw, ph = self._to_physical_rect(sel)
            dim_text = f"{pw} × {ph}"
            fm = painter.fontMetrics()
            tw = fm.horizontalAdvance(dim_text) + 12
            th = fm.height() + 6
            tx = sel.left()
            ty = sel.top() - th - 4
            if ty < 4:
                ty = sel.top() + 4
            label_rect = QRect(tx, ty, tw, th)
            painter.fillRect(label_rect, QColor(15, 23, 42, 220))
            painter.setPen(QColor("#F8FAFC"))
            painter.drawText(label_rect, Qt.AlignmentFlag.AlignCenter, dim_text)

        painter.end()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.RightButton:
            self._cancel()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            pt = event.position().toPoint()
            self._origin = pt
            self._current = pt
            self._dragging = True
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._dragging:
            self._current = event.position().toPoint()
            self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            self._current = event.position().toPoint()
            local_rect = self._current_selection_rect()
            if local_rect.width() < MIN_SNIP_PIXELS or local_rect.height() < MIN_SNIP_PIXELS:
                self._cancel()
                return
            px, py, pw, ph = self._to_physical_rect(local_rect)
            if pw < MIN_SNIP_PIXELS or ph < MIN_SNIP_PIXELS:
                self._cancel()
                return
            self._emitted = True
            self.hide()
            self.region_selected.emit(px, py, pw, ph)
            self.close()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self._cancel()
            return
        super().keyPressEvent(event)

    def _cancel(self) -> None:
        if not self._emitted:
            self._emitted = True
            self.hide()
            self.cancelled.emit()
            self.close()
