"""Single-image paged reader view with left/right navigation."""
from __future__ import annotations

import time
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from ..workers import run_async
from .base import label, text_button


def _decode_image(path: str) -> QImage:
    image = QImage(path)
    return image.copy() if not image.isNull() else image


class PagedReaderView(QWidget):
    """Show one complete image at a time; click left/right or press arrows to turn."""

    page_changed = Signal(int, int)
    zoom_changed = Signal(float)

    def __init__(self, ctx, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._paths: list[str] = []
        self._index = 0
        self._generation = 0
        self._pixmap: QPixmap | None = None
        self._loaded_path = ""
        self._last_wheel = 0.0
        custom = bool(ctx.settings.get("reader_zoom_custom", False))
        self._zoom = float(ctx.settings.get("reader_zoom", 1.0) or 1.0) if custom else 1.0
        self.setFocusPolicy(Qt.StrongFocus)
        self._build()

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(False)
        self.scroll.setFrameShape(QScrollArea.NoFrame)
        self.scroll.setAlignment(Qt.AlignCenter)
        self.scroll.setStyleSheet(
            "QScrollArea { background: #FFFAF6; border: none; }"
        )
        self.scroll.viewport().setObjectName("PagedViewport")
        self.scroll.viewport().setStyleSheet(
            "QWidget#PagedViewport { background: #FFFAF6; cursor: pointer; }"
        )
        self.image_label = QLabel()
        self.image_label.setAlignment(Qt.AlignCenter)
        self.image_label.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.image_label.setStyleSheet("background: transparent;")
        self.scroll.setWidget(self.image_label)
        self.scroll.viewport().installEventFilter(self)
        root.addWidget(self.scroll, 1)

        bar = QLabel()
        bar.setObjectName("ReaderFooter")
        bar.setStyleSheet(
            "QLabel#ReaderFooter { background: #FFFDFB; border-top: 1px solid #F5EBE4; }"
        )
        self.control_bar = bar
        bar.setFixedHeight(46)
        fl = QHBoxLayout(bar)
        fl.setContentsMargins(16, 6, 16, 6)
        fl.setSpacing(10)
        self.prev_btn = text_button("上一页", "back", cls="ghost")
        self.prev_btn.clicked.connect(self.prev_page)
        self.next_btn = text_button("下一页", "chevron_right", cls="ghost")
        self.next_btn.clicked.connect(self.next_page)
        self.page_label = label("第 0 / 0 页", "muted")
        self.page_label.setAlignment(Qt.AlignCenter)
        fl.addStretch(1)
        fl.addWidget(self.prev_btn)
        fl.addWidget(self.page_label)
        fl.addWidget(self.next_btn)
        fl.addStretch(1)
        root.addWidget(bar)

    # -- data -----------------------------------------------------------
    @property
    def current_index(self) -> int:
        return self._index

    @property
    def total(self) -> int:
        return len(self._paths)

    @property
    def zoom_factor(self) -> float:
        return self._zoom

    def set_paths(self, paths: list[str], index: int = 0, *, emit: bool = True) -> None:
        new_paths = [str(p or "") for p in paths]
        same = new_paths == self._paths
        self._paths = new_paths
        total = len(self._paths)
        target = max(0, min(total - 1, int(index))) if total else 0
        if not same or target != self._index:
            self._index = target
            self._display_current(force=True)
        if emit:
            self.page_changed.emit(self._index, total)

    def set_path(self, index: int, path: str) -> None:
        if not (0 <= index < len(self._paths)):
            return
        value = str(path or "")
        if self._paths[index] == value:
            return
        self._paths[index] = value
        if index == self._index:
            self._display_current(force=True)

    def set_message(self, text: str) -> None:
        """Show a status/error line for the current page when no image is loaded."""
        if self._pixmap is not None and self._loaded_path == self._current_path():
            return
        self.image_label.setText(text)
        self.image_label.resize(self.scroll.viewport().size())

    def set_zoom(self, value: float, *, persist: bool = True, emit: bool = True) -> None:
        value = max(0.35, min(3.0, round(float(value), 2)))
        if abs(value - self._zoom) < 0.005:
            return
        self._zoom = value
        if persist:
            self.ctx.settings.set("reader_zoom_custom", True)
            self.ctx.settings.set("reader_zoom", float(value))
            self.ctx.settings.save()
        self._rescale()
        if emit:
            self.zoom_changed.emit(value)

    def goto(self, index: int, *, emit: bool = True, force: bool = False) -> None:
        total = len(self._paths)
        target = max(0, min(total - 1, int(index))) if total else 0
        changed = target != self._index
        self._index = target
        if force or changed or self._pixmap is None:
            self._display_current()
        if emit:
            self.page_changed.emit(self._index, total)

    def prev_page(self) -> None:
        if self._index > 0:
            self.goto(self._index - 1)

    def next_page(self) -> None:
        if self._index + 1 < len(self._paths):
            self.goto(self._index + 1)

    # -- image ----------------------------------------------------------
    def _current_path(self) -> str:
        if not (0 <= self._index < len(self._paths)):
            return ""
        return self._paths[self._index]

    def _display_current(self, *, force: bool = False) -> None:
        self._generation += 1
        generation = self._generation
        total = len(self._paths)
        if not total:
            self._pixmap = None
            self._loaded_path = ""
            self.image_label.clear()
            self.image_label.setText("暂无图片")
            self.image_label.resize(self.scroll.viewport().size())
            self.page_label.setText("第 0 / 0 页")
            self.prev_btn.setEnabled(False)
            self.next_btn.setEnabled(False)
            return
        self.page_label.setText(f"第 {self._index + 1} / {total} 页")
        self.prev_btn.setEnabled(self._index > 0)
        self.next_btn.setEnabled(self._index + 1 < total)
        path = self._current_path()
        if not force and self._pixmap is not None and self._loaded_path == path:
            return
        if not path or not Path(path).exists():
            self._pixmap = None
            self._loaded_path = ""
            self.image_label.clear()
            self.image_label.setText(f"正在加载第 {self._index + 1} 页…")
            self.image_label.resize(self.scroll.viewport().size())
            return
        self.image_label.setText("")
        run_async(
            _decode_image,
            path,
            on_result=lambda image: self._on_decoded(generation, path, image),
            on_error=lambda _msg: self._on_decoded(generation, path, QImage()),
        )

    def _on_decoded(self, generation: int, path: str, image: QImage) -> None:
        if generation != self._generation or image is None or image.isNull():
            return
        try:
            self._pixmap = QPixmap.fromImage(image)
            self._loaded_path = path
            self._rescale()
        except RuntimeError:
            pass

    def _rescale(self) -> None:
        if self._pixmap is None or self._pixmap.isNull():
            return
        vw = max(120, self.scroll.viewport().width() - 8)
        vh = max(120, self.scroll.viewport().height() - 8)
        sw, sh = self._pixmap.width(), self._pixmap.height()
        if sw <= 0 or sh <= 0:
            return
        fit = min(vw / sw, vh / sh)
        scale = fit * self._zoom
        target_w = max(1, min(16000, int(sw * scale)))
        target_h = max(1, min(16000, int(sh * scale)))
        scaled = self._pixmap.scaled(
            target_w, target_h, Qt.KeepAspectRatio, Qt.SmoothTransformation
        )
        self.image_label.setPixmap(scaled)
        self.image_label.resize(scaled.size())
        self.scroll.verticalScrollBar().setValue(0)
        self.scroll.horizontalScrollBar().setValue(0)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._rescale()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self._rescale)

    # -- zoom -----------------------------------------------------------
    def zoom_in(self) -> None:
        self.set_zoom(self._zoom * 1.15)

    def zoom_out(self) -> None:
        self.set_zoom(self._zoom / 1.15)

    def reset_zoom(self) -> None:
        self.set_zoom(1.0)

    # -- input ----------------------------------------------------------
    def eventFilter(self, obj, event) -> bool:
        if obj is self.scroll.viewport():
            if event.type() == event.Type.MouseButtonRelease:
                if event.button() == Qt.LeftButton and not (event.modifiers() & Qt.ControlModifier):
                    pos = event.position().toPoint()
                    if pos.x() < self.scroll.viewport().width() // 2:
                        self.prev_page()
                    else:
                        self.next_page()
                    return True
            elif event.type() == event.Type.Wheel:
                delta = event.angleDelta().y()
                if event.modifiers() & Qt.ControlModifier:
                    if delta > 0:
                        self.zoom_in()
                    elif delta < 0:
                        self.zoom_out()
                    event.accept()
                    return True
                now = time.monotonic()
                if abs(delta) >= 20 and now - self._last_wheel > 0.22:
                    self._last_wheel = now
                    if delta > 0:
                        self.prev_page()
                    else:
                        self.next_page()
                    event.accept()
                    return True
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event) -> None:
        key = event.key()
        if key in (Qt.Key_Left, Qt.Key_Up, Qt.Key_PageUp):
            self.prev_page()
            event.accept()
        elif key in (Qt.Key_Right, Qt.Key_Down, Qt.Key_PageDown, Qt.Key_Space):
            self.next_page()
            event.accept()
        elif key == Qt.Key_Home:
            self.goto(0)
            event.accept()
        elif key == Qt.Key_End:
            self.goto(len(self._paths) - 1)
            event.accept()
        else:
            super().keyPressEvent(event)
