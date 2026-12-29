"""Reusable low-level widgets: navigation, covers, pills, toasts, spinners."""
from __future__ import annotations

import hashlib
from typing import Callable, Iterable

from PySide6.QtCore import (
    QEasingCurve,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QButtonGroup,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..covers import CoverLoader
from ..theme import ACCENT, GOLD, GREEN, PURPLE, icon, pixmap_icon
from ..config import COLORS


# ---------------------------------------------------------------------------
# Basic helpers
# ---------------------------------------------------------------------------

def label(text: str = "", role: str | None = None, wrap: bool = False) -> QLabel:
    widget = QLabel(text)
    if role:
        widget.setProperty("role", role)
    widget.setWordWrap(wrap)
    widget.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return widget


def set_role(widget: QWidget, role: str) -> None:
    widget.setProperty("role", role)
    widget.style().unpolish(widget)
    widget.style().polish(widget)


def icon_button(
    name: str,
    tooltip: str = "",
    *,
    color: str = "#8C6B5A",
    size: int = 18,
    button_size: int = 36,
    cls: str = "ghost",
) -> QPushButton:
    button = QPushButton()
    button.setProperty("class", cls)
    button.setIcon(icon(name, color, size))
    button.setIconSize(QSize(size, size))
    button.setFixedSize(button_size, button_size)
    button.setCursor(Qt.PointingHandCursor)
    if tooltip:
        button.setToolTip(tooltip)
    return button


def text_button(
    text: str,
    name: str | None = None,
    *,
    cls: str = "soft",
    color: str = "#3A261D",
    icon_size: int = 16,
) -> QPushButton:
    button = QPushButton(text)
    button.setProperty("class", cls)
    button.setCursor(Qt.PointingHandCursor)
    if name:
        button.setIcon(icon(name, color, icon_size))
        button.setIconSize(QSize(icon_size, icon_size))
    return button


def divider() -> QFrame:
    line = QFrame()
    line.setObjectName("Divider")
    line.setFixedHeight(1)
    return line


def hline_spacer() -> QWidget:
    spacer = QWidget()
    spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
    return spacer


# ---------------------------------------------------------------------------
# Cover
# ---------------------------------------------------------------------------

class CoverLabel(QWidget):
    clicked = Signal()

    def __init__(
        self,
        width: int,
        height: int,
        radius: int = 12,
        parent: QWidget | None = None,
        *,
        clickable: bool = True,
        show_placeholder_text: bool = True,
        stretch: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setFixedSize(width, height)
        self._radius = radius
        self._stretch = stretch
        self._pixmap: QPixmap | None = None
        self._badge = ""
        self._badge_color = ACCENT
        self._album_id = ""
        self._hover = False
        self._show_text = show_placeholder_text
        self.setCursor(Qt.PointingHandCursor if clickable else Qt.ArrowCursor)
        self._clickable = clickable
        self.setAttribute(Qt.WA_Hover, True)

    def load(self, album_id: str, preferred: str = "", size: str = "_3x4") -> None:
        self._album_id = str(album_id)
        self._pixmap = None
        self.update()
        CoverLoader.instance().request(album_id, preferred, size, self._on_cover)

    def _on_cover(self, pixmap: QPixmap | None) -> None:
        self._pixmap = pixmap
        self.update()

    def set_badge(self, text: str, color: str = ACCENT) -> None:
        self._badge = text
        self._badge_color = color
        self.update()

    def set_cover(self, pixmap: QPixmap | None) -> None:
        self._pixmap = pixmap
        self.update()

    def enterEvent(self, event) -> None:
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._clickable and event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, self._radius, self._radius)
        painter.setClipPath(path)

        if self._pixmap and not self._pixmap.isNull():
            source = self._pixmap
            if self._stretch:
                # Fill the whole cell without preserving the source aspect ratio.
                painter.drawPixmap(rect.toRect(), source)
            else:
                # Keep the source's full width or height, scale proportionally
                # and center-crop the overflowing edge (no distortion).
                sw, sh = source.width(), source.height()
                target_ratio = rect.width() / max(1.0, rect.height())
                src_ratio = sw / max(1, sh)
                if src_ratio > target_ratio:
                    crop_w = sh * target_ratio
                    crop_rect = QRectF((sw - crop_w) / 2.0, 0, crop_w, sh)
                else:
                    crop_h = sw / max(0.01, target_ratio)
                    crop_rect = QRectF(0, (sh - crop_h) / 2.0, sw, crop_h)
                painter.drawPixmap(rect, source, crop_rect)
        else:
            self._paint_placeholder(painter, rect)

        if self._badge:
            self._paint_badge(painter, rect)

        if self._hover:
            painter.setPen(QPen(QColor(232, 132, 60, 190), 1.4))
            painter.setBrush(Qt.NoBrush)
            painter.drawPath(path)
        else:
            painter.setPen(QPen(QColor(245, 235, 228, 255), 1))
            painter.setBrush(Qt.NoBrush)
            painter.drawPath(path)
        painter.end()

    def _paint_placeholder(self, painter: QPainter, rect: QRectF) -> None:
        seed = int(hashlib.md5(self._album_id.encode()).hexdigest()[:6], 16) if self._album_id else 0
        palettes = [
            ("#FFF3EA", "#FDE6D4"),
            ("#FDF5EF", "#F9E8DC"),
            ("#FFF7F1", "#FBE3D0"),
            ("#FFF0E4", "#F8E0D2"),
            ("#FDF3EB", "#FCE6DA"),
        ]
        start, end = palettes[seed % len(palettes)]
        gradient = QLinearGradient(rect.topLeft(), rect.bottomRight())
        gradient.setColorAt(0, QColor(start))
        gradient.setColorAt(1, QColor(end))
        painter.fillRect(rect, gradient)
        painter.setBrush(QColor(232, 132, 60, 16))
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(QPoint(int(rect.width() * 0.78), int(rect.height() * 0.2)), int(rect.width() * 0.23), int(rect.width() * 0.23))
        painter.drawEllipse(QPoint(int(rect.width() * 0.2), int(rect.height() * 0.85)), int(rect.width() * 0.3), int(rect.width() * 0.3))
        if self._show_text:
            painter.setPen(QColor(162, 133, 113, 110))
            font = QFont("Microsoft YaHei UI", max(14, int(rect.width() * 0.13)))
            font.setWeight(QFont.Black)
            painter.setFont(font)
            painter.drawText(rect, Qt.AlignCenter, "P")

    def _paint_badge(self, painter: QPainter, rect: QRectF) -> None:
        font = QFont("Microsoft YaHei UI", 8)
        font.setWeight(QFont.Bold)
        painter.setFont(font)
        metrics = QFontMetrics(font)
        width = metrics.horizontalAdvance(self._badge) + 16
        badge_rect = QRectF(rect.left() + 10, rect.top() + 10, width, 25)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(self._badge_color))
        painter.drawRoundedRect(badge_rect, 8, 8)
        painter.setPen(QColor("#FFFFFF"))
        painter.drawText(badge_rect, Qt.AlignCenter, self._badge)


# ---------------------------------------------------------------------------
# Navigation
# ---------------------------------------------------------------------------

class NavButton(QAbstractButton):
    def __init__(self, text: str, icon_name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setText(text)
        self._icon_name = icon_name
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(46)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._hover = False
        self.setAttribute(Qt.WA_Hover, True)

    def sizeHint(self) -> QSize:
        return QSize(190, 46)

    def enterEvent(self, event) -> None:
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.Antialiasing)
            rect = QRectF(self.rect()).adjusted(6, 2, -6, -2)
            path = QPainterPath()
            path.addRoundedRect(rect, 11, 11)
            checked = self.isChecked()
            if checked:
                painter.fillPath(path, QColor("#FFF3EA"))
                painter.setPen(QPen(QColor(232, 132, 60, 90), 1))
                painter.drawPath(path)
                bar = QRectF(rect.left() + 0.5, rect.center().y() - 10, 3, 20)
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(ACCENT))
                painter.drawRoundedRect(bar, 1.5, 1.5)
            elif self._hover:
                painter.fillPath(path, QColor("#FDF5EF"))

            color = "#CC7435" if checked else ("#3A261D" if self._hover else "#8C6B5A")
            pixmap = pixmap_icon(self._icon_name, color, 19)
            painter.drawPixmap(22, int((self.height() - 19) / 2), pixmap)
            font = QFont("Microsoft YaHei UI", 10)
            font.setWeight(QFont.DemiBold if checked else QFont.Medium)
            painter.setFont(font)
            painter.setPen(QColor("#CC7435" if checked else ("#3A261D" if self._hover else "#8C6B5A")))
            painter.drawText(QRectF(55, 0, self.width() - 66, self.height()), Qt.AlignVCenter | Qt.AlignLeft, self.text())
        finally:
            painter.end()


class SegmentedControl(QFrame):
    changed = Signal(str)

    def __init__(self, options: Iterable[tuple[str, str]], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setStyleSheet(
            "QFrame { background: #FDF5EF; border: 1px solid rgba(58, 38, 29, 15); border-radius: 10px; }"
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(2)
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._buttons: dict[str, QPushButton] = {}
        for index, (text, value) in enumerate(options):
            button = QPushButton(text)
            button.setProperty("class", "seg")
            button.setCheckable(True)
            button.setCursor(Qt.PointingHandCursor)
            self._group.addButton(button, index)
            self._buttons[value] = button
            layout.addWidget(button)
            button.clicked.connect(lambda _checked=False, v=value: self._on_clicked(v))
        if self._buttons:
            next(iter(self._buttons.values())).setChecked(True)

    def _on_clicked(self, value: str) -> None:
        self.changed.emit(value)

    def value(self) -> str:
        for value, button in self._buttons.items():
            if button.isChecked():
                return value
        return ""

    def set_value(self, value: str, emit: bool = False) -> None:
        button = self._buttons.get(value)
        if button is None:
            return
        button.setChecked(True)
        if emit:
            self.changed.emit(value)


# ---------------------------------------------------------------------------
# Misc
# ---------------------------------------------------------------------------

class TagLabel(QLabel):
    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(str(text or ""), parent)
        self.tag = str(text or "")
        self.setProperty("role", "tag")
        self.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self._refresh_translation()
        from ..gallery.tags_cn import connect_tag_refresh

        connect_tag_refresh(self, self._refresh_translation)

    def _refresh_translation(self) -> None:
        from ..gallery.tags_cn import translate_tag

        translation = translate_tag(self.tag)
        self.setText(f"{self.tag}（{translation}）" if translation else self.tag)
        self.setToolTip(f"{self.tag}（{translation}）" if translation else self.tag)


class TagButton(QPushButton):
    """Tag chip that jumps to a search for the tag when clicked."""

    tag_clicked = Signal(str)

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(str(text or ""), parent)
        self.tag = str(text or "")
        self.setProperty("class", "tag")
        self.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.setCursor(Qt.PointingHandCursor)
        self._refresh_translation()
        from ..gallery.tags_cn import connect_tag_refresh

        connect_tag_refresh(self, self._refresh_translation)
        self.clicked.connect(lambda: self.tag_clicked.emit(self.tag))

    def _refresh_translation(self) -> None:
        from ..gallery.tags_cn import translate_tag

        translation = translate_tag(self.tag)
        display = f"{self.tag}（{translation}）" if translation else self.tag
        self.setText(display)
        self.setToolTip(f"搜索标签「{display}」")


class Avatar(QWidget):
    def __init__(self, text: str = "J", size: int = 40, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._text = text
        self.setFixedSize(size, size)

    def set_text(self, text: str) -> None:
        self._text = text[:1].upper() if text else "J"
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        gradient = QLinearGradient(rect.topLeft(), rect.bottomRight())
        gradient.setColorAt(0, QColor("#E8843C"))
        gradient.setColorAt(1, QColor("#E8843C"))
        painter.setPen(Qt.NoPen)
        painter.setBrush(gradient)
        painter.drawEllipse(rect)
        font = QFont("Microsoft YaHei UI", max(9, int(rect.width() * 0.38)))
        font.setWeight(QFont.Bold)
        painter.setFont(font)
        painter.setPen(QColor("#FFFFFF"))
        painter.drawText(rect, Qt.AlignCenter, self._text)
        painter.end()


class Spinner(QWidget):
    def __init__(self, size: int = 20, color: str = ACCENT, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._angle = 0
        self._color = QColor(color)
        self.setFixedSize(size, size)
        self._timer = QTimer(self)
        self._timer.setInterval(28)
        self._timer.timeout.connect(self._tick)

    def start(self) -> None:
        self._timer.start()
        self.show()

    def stop(self) -> None:
        self._timer.stop()
        self.hide()

    def _tick(self) -> None:
        self._angle = (self._angle + 12) % 360
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(2, 2, -2, -2)
        pen = QPen(QColor(255, 255, 255, 28), 2.4)
        pen.setCapStyle(Qt.RoundCap)
        painter.setPen(pen)
        painter.drawArc(rect, 0, 360 * 16)
        pen.setColor(self._color)
        painter.setPen(pen)
        painter.drawArc(rect, (90 - self._angle) * 16, 100 * 16)
        painter.end()


class ClickableFrame(QFrame):
    clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setCursor(Qt.PointingHandCursor)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


# ---------------------------------------------------------------------------
# Toasts
# ---------------------------------------------------------------------------

class Toast(QFrame):
    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("Toast")
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setVisible(False)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(15, 11, 18, 11)
        layout.setSpacing(10)
        self._icon = QLabel()
        self._icon.setFixedSize(18, 18)
        self._text = QLabel()
        self._text.setStyleSheet("color: #3A261D; font-size: 12px;")
        layout.addWidget(self._icon)
        layout.addWidget(self._text)
        self._effect = QGraphicsOpacityEffect(self)
        self._effect.setOpacity(0.0)
        self.setGraphicsEffect(self._effect)
        self._fade = QPropertyAnimation(self._effect, b"opacity", self)
        self._fade.setDuration(180)
        self._fade.setEasingCurve(QEasingCurve.OutCubic)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide_animated)
        self._move_anim: QPropertyAnimation | None = None

    def show_message(self, message: str, kind: str = "info", duration: int = 2600) -> None:
        colors = {"info": "#F0A060", "success": GREEN, "error": "#D9534F", "warning": GOLD}
        names = {"info": "info", "success": "check", "error": "info", "warning": "info"}
        self._icon.setPixmap(pixmap_icon(names.get(kind, "info"), colors.get(kind, ACCENT), 18))
        self._text.setText(message)
        self.adjustSize()
        self._reposition()
        self._effect.setOpacity(0.0)
        self.show()
        self.raise_()
        self._fade.stop()
        self._fade.setStartValue(0.0)
        self._fade.setEndValue(1.0)
        self._fade.start()
        self._timer.start(duration)

    def hide_animated(self) -> None:
        self._fade.stop()
        self._fade.setStartValue(self._effect.opacity())
        self._fade.setEndValue(0.0)
        self._fade.finished.connect(self._finish_hide)
        self._fade.start()

    def _finish_hide(self) -> None:
        try:
            self._fade.finished.disconnect(self._finish_hide)
        except Exception:
            pass
        if self._effect.opacity() <= 0.01:
            self.hide()

    def _reposition(self) -> None:
        parent = self.parentWidget()
        if not parent:
            return
        x = max(20, (parent.width() - self.width()) // 2)
        y = parent.height() - self.height() - 30
        self.move(x, y)


class ToastManager:
    def __init__(self, window: QWidget) -> None:
        self.window = window
        self.toast = Toast(window)

    def show(self, message: str, kind: str = "info", duration: int = 2600) -> None:
        self.toast.show_message(message, kind, duration)


def show_toast(widget: QWidget | None, message: str, kind: str = "info", duration: int = 2600) -> None:
    if widget is None:
        return
    window = widget.window()
    manager = getattr(window, "_toast_manager", None)
    if manager is None:
        manager = ToastManager(window)
        setattr(window, "_toast_manager", manager)
    manager.show(message, kind, duration)
