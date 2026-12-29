"""Inline long-strip chapter reader used inside the detail page."""
from __future__ import annotations

import shutil
import uuid
from pathlib import Path

from PySide6.QtCore import QEasingCurve, QEvent, QObject, QPoint, QPropertyAnimation, QRect, QSize, QTimer, Qt, QUrl, Signal
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QImage,
    QImageReader,
    QKeySequence,
    QPainter,
    QPixmap,
    QShortcut,
)
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..config import CACHE_DIR
from ..context import AppContext
from ..models import AlbumDetail, ChapterInfo
from ..theme import ACCENT
from ..upscale import MODEL_ORDER, MODEL_SPECS, UpscaleOptions, UpscaleService, model_label
from ..widgets.base import SegmentedControl, Spinner, icon_button, label, text_button
from ..widgets.fullscreen import FullscreenChrome
from ..widgets.paged_reader import PagedReaderView
from ..workers import run_async


class ReaderSession(QObject):
    """Downloads page files in the background, at most four at a time."""

    meta_ready = Signal(int)
    page_ready = Signal(int, str)
    page_failed = Signal(int, str)
    failed = Signal(str)

    MAX_ACTIVE = 4

    def __init__(self, ctx: AppContext, album: AlbumDetail, chapter: ChapterInfo) -> None:
        super().__init__()
        self.ctx = ctx
        self.album = album
        self.chapter = chapter
        self.photo = None
        self.total = 0
        self.cache_dir = CACHE_DIR / "reader" / str(chapter.photo_id)
        self._ready: dict[int, str] = {}
        self._pending: set[int] = set()
        self._queue: list[int] = []
        self._active = 0
        self._stopped = False
        self._started = False

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        run_async(
            self.ctx.service.photo_detail,
            self.chapter.photo_id,
            fetch_album=False,
            on_result=self._on_meta,
            on_error=self._on_meta_error,
        )

    def restart(self) -> None:
        self._started = False
        self._stopped = False
        self.photo = None
        self.total = 0
        self._ready.clear()
        self._pending.clear()
        self._queue.clear()
        self._active = 0
        self.start()

    def _on_meta(self, photo) -> None:
        if self._stopped:
            return
        try:
            self.photo = photo
            self.total = len(photo)
        except Exception as exc:
            self.failed.emit(f"无法读取章节信息：{exc}")
            return
        if self.total <= 0:
            self.failed.emit("该章节没有可阅读的图片")
            return
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        self.meta_ready.emit(self.total)
        self.request_all()

    def _on_meta_error(self, message: str) -> None:
        if not self._stopped:
            self.failed.emit(message)

    def page_path(self, index: int) -> Path | None:
        if self.photo is None or not (0 <= index < self.total):
            return None
        try:
            image = self.photo[index]
        except Exception:
            return None
        suffix = image.img_file_suffix or ".jpg"
        return self.cache_dir / f"{index + 1:05d}{suffix}"

    def request_all(self) -> None:
        for index in range(self.total):
            self.request(index)

    def request(self, index: int, *, priority: bool = False) -> None:
        if self._stopped or self.photo is None or not (0 <= index < self.total):
            return
        if index in self._ready:
            QTimer.singleShot(0, lambda: self._emit_cached(index))
            return
        if index in self._pending or index in self._queue:
            if priority and index in self._queue:
                self._queue.remove(index)
                self._queue.insert(0, index)
            return
        path = self.page_path(index)
        if path is not None and path.exists() and path.stat().st_size > 100:
            self._ready[index] = str(path)
            QTimer.singleShot(0, lambda: self._emit_cached(index))
            return
        try:
            self.photo[index]  # validate that image metadata can be created
        except Exception as exc:
            self.page_failed.emit(index, f"无法生成图片信息：{exc}")
            return
        if priority:
            self._queue.insert(0, index)
        else:
            self._queue.append(index)
        self._pump()

    def _pump(self) -> None:
        while not self._stopped and self._active < self.MAX_ACTIVE and self._queue:
            index = self._queue.pop(0)
            if index in self._pending or index in self._ready:
                continue
            self._pending.add(index)
            self._active += 1
            image = self.photo[index]
            run_async(
                self._download,
                index,
                image,
                on_result=lambda result, i=index: self._on_downloaded(i, result),
                on_error=lambda message, i=index: self._on_download_error(i, message),
            )

    def _emit_cached(self, index: int) -> None:
        if self._stopped:
            return
        path = self._ready.get(index)
        if path:
            self.page_ready.emit(index, path)

    def _download(self, index: int, image) -> str:
        path = self.page_path(index)
        if path is None:
            raise RuntimeError("页面路径无效")
        if path.exists() and path.stat().st_size > 100:
            return str(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f"{path.stem}.part{path.suffix}")
        try:
            client = self.ctx.service.client()
            client.download_by_image_detail(image, str(temp), decode_image=True)
            if not temp.exists() or temp.stat().st_size < 100:
                raise RuntimeError("图片为空")
            if path.exists():
                path.unlink()
            temp.replace(path)
            return str(path)
        finally:
            try:
                if temp.exists():
                    temp.unlink()
            except Exception:
                pass

    def _on_downloaded(self, index: int, path: str) -> None:
        self._active = max(0, self._active - 1)
        self._pending.discard(index)
        self._ready[index] = path
        if not self._stopped:
            self.page_ready.emit(index, path)
        self._pump()

    def _on_download_error(self, index: int, message: str) -> None:
        self._active = max(0, self._active - 1)
        self._pending.discard(index)
        if not self._stopped:
            self.page_failed.emit(index, message)
        self._pump()

    def stop(self) -> None:
        self._stopped = True
        self._queue.clear()

    def clear_cache(self) -> None:
        try:
            shutil.rmtree(self.cache_dir, ignore_errors=True)
        except Exception:
            pass


def _decode_strip_image(path: str, width: int) -> QImage:
    reader = QImageReader(path)
    reader.setAutoTransform(True)
    size = reader.size()
    if size.isValid() and width > 0 and size.width() > width:
        target = QSize(width, max(1, int(size.height() * width / size.width())))
        reader.setScaledSize(target)
    return reader.read()


class StripPage(QWidget):
    """One page in a vertically continuous strip."""

    def __init__(self, index: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.index = index
        self.path: str | None = None
        self.enhanced_path: str | None = None
        self.error: str = ""
        self._use_enhanced = True
        self._enhanced_only = False
        self._image_size = None
        self._pixmap: QPixmap | None = None
        self._loaded_path = ""
        self._loading_path = ""
        self._load_generation = 0
        self._view_width = 0
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.setMinimumHeight(240)

    def image_size(self):
        """Original image dimensions, available before full decode."""
        return self._image_size

    def set_view_width(self, width: int) -> None:
        width = max(100, int(width))
        changed = abs(width - self._view_width) > 32
        self._view_width = width
        self.setFixedWidth(width)
        self._update_height()
        if changed and (self._pixmap is not None or self._loading_path):
            self.release()

    def set_path(self, path: str) -> None:
        self.path = path
        self.error = ""
        self._loaded_path = ""
        if self._pixmap is not None:
            self._pixmap = None
        if self._image_size is None:
            reader = QImageReader(path)
            size = reader.size()
            if size.isValid():
                self._image_size = size
                self._update_height()
        self.update()

    def set_error(self, message: str) -> None:
        self.error = message or "加载失败"
        self.update()

    def set_enhanced(self, path: str) -> None:
        self.enhanced_path = path
        # Loading is driven by the reader's visibility pass.  This avoids
        # decoding pages that are already outside the viewport.


    def set_use_enhanced(self, enabled: bool) -> None:
        if self._use_enhanced == enabled:
            return
        self._use_enhanced = enabled
        self._pixmap = None
        self._loaded_path = ""
        self._load_generation += 1
        self._loading_path = ""
        self.update()

    def set_enhanced_only(self, enabled: bool) -> None:
        self._enhanced_only = bool(enabled)
        self._pixmap = None
        self._loaded_path = ""
        self._load_generation += 1
        self._loading_path = ""
        self.update()

    def clear_enhanced(self) -> None:
        self.enhanced_path = None
        self._pixmap = None
        self._loaded_path = ""
        self._load_generation += 1
        self._loading_path = ""
        self.update()

    def _desired_path(self) -> str:
        if self._use_enhanced and self.enhanced_path:
            return self.enhanced_path
        if self._enhanced_only:
            return ""
        return self.path or ""

    def ensure_loaded(self) -> None:
        path = self._desired_path()
        if not path:
            return
        if self._pixmap is not None and self._loaded_path == path:
            return
        if self._loading_path == path:
            return
        self._load_generation += 1
        generation = self._load_generation
        self._loading_path = path
        width = max(320, min(3200, self._view_width or 1200))
        run_async(
            _decode_strip_image,
            path,
            width,
            on_result=lambda image: self._on_image_loaded(generation, path, image),
            on_error=lambda message: self._on_image_error(generation, message),
        )

    def _on_image_loaded(self, generation: int, path: str, image: QImage) -> None:
        if generation != self._load_generation:
            return
        self._loading_path = ""
        try:
            if image is None or image.isNull():
                self.error = "图片无法显示"
                self.update()
                return
            pixmap = QPixmap.fromImage(image)
            if pixmap.isNull():
                self.error = "图片无法显示"
                self.update()
                return
            self._pixmap = pixmap
            self._loaded_path = path
            self.error = ""
            self.update()
        except RuntimeError:
            pass

    def _on_image_error(self, generation: int, message: str) -> None:
        if generation != self._load_generation:
            return
        self._loading_path = ""
        self.error = message or "图片加载失败"
        try:
            self.update()
        except RuntimeError:
            pass

    def release(self) -> None:
        self._load_generation += 1
        self._loading_path = ""
        if self._pixmap is not None:
            self._pixmap = None
            self._loaded_path = ""
            self.update()

    def _update_height(self) -> None:
        if self._image_size and self._image_size.width() > 0:
            height = int(self._view_width * self._image_size.height() / self._image_size.width())
            self.setFixedHeight(max(180, min(height, 24000)))
        else:
            self.setFixedHeight(max(400, int(self._view_width * 1.42)))

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        rect = self.rect()
        painter.fillRect(rect, QColor("#FFFAF6"))
        if self._pixmap is not None:
            scaled_h = int(rect.width() * self._pixmap.height() / max(1, self._pixmap.width()))
            draw_h = min(rect.height(), scaled_h)
            target = QRect(0, 0, rect.width(), draw_h)
            painter.drawPixmap(target, self._pixmap, self._pixmap.rect())
            if draw_h < rect.height():
                painter.fillRect(QRect(0, draw_h, rect.width(), rect.height() - draw_h), QColor("#FFFAF6"))
        else:
            painter.fillRect(rect.adjusted(0, 0, 0, -1), QColor("#0E111A"))
            painter.setPen(QColor("#A28571"))
            font = painter.font()
            font.setPointSize(10)
            painter.setFont(font)
            if self.error:
                text = self.error
            elif self._enhanced_only and self._use_enhanced:
                text = "正在超分…"
            else:
                text = "加载中…"
            painter.drawText(rect, Qt.AlignCenter, text)
            painter.setPen(QColor("#2A3042"))
            painter.drawLine(0, rect.height() - 1, rect.width(), rect.height() - 1)
        # Small page number in the top-left, useful while scrolling.
        badge = QRect(10, 10, 38, 22)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(0, 0, 0, 128))
        painter.drawRoundedRect(badge, 6, 6)
        painter.setPen(QColor("#8C6B5A"))
        font = painter.font()
        font.setPointSize(8)
        painter.setFont(font)
        painter.drawText(badge, Qt.AlignCenter, str(self.index + 1))
        painter.end()


class SmoothScrollArea(QScrollArea):
    """Long-strip scroll area with inertial wheel/keyboard scrolling."""

    zoom_requested = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        bar = self.verticalScrollBar()
        bar.setSingleStep(80)
        self._animation = QPropertyAnimation(bar, b"value", self)
        self._animation.setDuration(170)
        self._animation.setEasingCurve(QEasingCurve.OutCubic)

    def wheelEvent(self, event) -> None:
        if event.modifiers() & Qt.ControlModifier:
            self.zoom_requested.emit(event.angleDelta().y())
            event.accept()
            return
        pixels = event.pixelDelta().y()
        delta = pixels if pixels else int(event.angleDelta().y() * 0.9)
        if delta:
            self.animate_by(-delta)
            event.accept()
            return
        super().wheelEvent(event)

    def animate_by(self, amount: int) -> None:
        self.animate_to(self.verticalScrollBar().value() + int(amount))

    def animate_to(self, target: int) -> None:
        bar = self.verticalScrollBar()
        target = max(0, min(bar.maximum(), int(target)))
        self._animation.stop()
        self._animation.setStartValue(bar.value())
        self._animation.setEndValue(target)
        self._animation.start()


class ReaderPane(QWidget):
    """Long-strip reader embedded in the detail page (no extra window)."""

    back_requested = Signal()
    position_changed = Signal(int, int)
    chapter_changed = Signal(int)

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.album: AlbumDetail | None = None
        self.chapter_index = 0
        self.session: ReaderSession | None = None
        self.pages: list[StripPage] = []
        self.total = 0
        self.loaded_count = 0
        self._downloading = False
        self._reflow_pending = False
        self.chapter: ChapterInfo | None = None
        self._token = ""
        self._upscaled_count = 0
        self._upscaled_done: set[int] = set()
        self._sr_enabled = False
        self._initial_position: tuple[int, int] | None = None
        self._fit_whole = not bool(ctx.settings.get("reader_zoom_custom", False))
        self._zoom = (
            float(ctx.settings.get("reader_zoom", 1.0) or 1.0)
            if not self._fit_whole else 1.0
        )
        self._read_mode = str(ctx.settings.get("reader_mode", "strip") or "strip")
        if self._read_mode not in ("strip", "page"):
            self._read_mode = "strip"
        self._paged_index = 0
        self._fullscreen = False
        self._options = UpscaleOptions.from_online_settings(ctx.settings)
        self.upscale = UpscaleService.instance()
        self._position_timer = QTimer(self)
        self._position_timer.setSingleShot(True)
        self._position_timer.setInterval(700)
        self._position_timer.timeout.connect(self._emit_position)
        self.setFocusPolicy(Qt.StrongFocus)
        self._build()
        self._fullscreen_chrome = FullscreenChrome(
            self.topbar, self.footer, self.paged_view.control_bar
        )
        self.upscale.page_ready.connect(self._on_upscaled)
        self.upscale.page_failed.connect(self._on_upscale_failed)
        self.upscale.unavailable.connect(self._on_upscale_unavailable)
        self._install_shortcuts()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        bar = QFrame()
        self.topbar = bar
        bar.setObjectName("ReaderBar")
        bar.setStyleSheet(
            "QFrame#ReaderBar { background: #FFFDFB; border-bottom: 1px solid #F5EBE4; }"
        )
        bar.setFixedHeight(64)
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(16, 9, 16, 9)
        bl.setSpacing(9)
        back = text_button("返回详情", "back", cls="ghost")
        back.clicked.connect(self.back_requested)
        bl.addWidget(back)
        title_box = QVBoxLayout()
        title_box.setSpacing(1)
        self.title_label = label("", "h3")
        self.title_label.setStyleSheet("font-size: 15px;")
        self.subtitle_label = label("", "dim")
        title_box.addWidget(self.title_label)
        title_box.addWidget(self.subtitle_label)
        bl.addLayout(title_box)
        bl.addStretch(1)
        self.status_label = label("正在加载章节…", "muted")
        bl.addWidget(self.status_label)
        self.prev_chapter_btn = text_button("上一章", "back", cls="ghost")
        self.prev_chapter_btn.clicked.connect(lambda: self.change_chapter(-1))
        self.next_chapter_btn = text_button("下一章", "chevron_right", cls="ghost")
        self.next_chapter_btn.clicked.connect(lambda: self.change_chapter(1))
        bl.addWidget(self.prev_chapter_btn)
        bl.addWidget(self.next_chapter_btn)
        self.read_mode_control = SegmentedControl([("连贯", "strip"), ("翻页", "page")])
        self.read_mode_control.setToolTip("连贯阅读：长条滚动；翻页阅读：单图显示，左右翻页")
        self.read_mode_control.set_value(self._read_mode)
        self.read_mode_control.changed.connect(self._set_read_mode)
        bl.addWidget(self.read_mode_control)
        self.mode_control = SegmentedControl([("超分", "sr"), ("原图", "original")])
        self.mode_control.setToolTip("超分模式加载超分后的图片；原图模式直接加载原图")
        self.mode_control.changed.connect(self._on_mode_changed)
        bl.addWidget(self.mode_control)
        self.cache_btn = icon_button("folder", "打开本地缓存", size=15, button_size=32)
        self.cache_btn.clicked.connect(self._open_cache)
        bl.addWidget(self.cache_btn)
        self.download_btn = text_button("下载本章", "download", cls="soft")
        self.download_btn.clicked.connect(self._download_chapter)
        bl.addWidget(self.download_btn)
        root.addWidget(bar)

        self.stack = QStackedWidget()
        self.loading_page = QWidget()
        ll = QVBoxLayout(self.loading_page)
        ll.setAlignment(Qt.AlignCenter)
        ll.setSpacing(12)
        self.spinner = Spinner(32)
        self.loading_label = label("正在加载章节图片…", "muted")
        ll.addWidget(self.spinner, 0, Qt.AlignHCenter)
        ll.addWidget(self.loading_label, 0, Qt.AlignHCenter)
        self.stack.addWidget(self.loading_page)

        self.scroll = SmoothScrollArea()
        self.scroll.setWidgetResizable(False)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.scroll.zoom_requested.connect(self._on_zoom_wheel)
        self.scroll.setStyleSheet("QScrollArea { background: #FFFAF6; border: none; }")
        self.scroll.verticalScrollBar().valueChanged.connect(self._schedule_position)
        self.strip = QWidget()
        self.strip.setObjectName("ReaderStrip")
        self.strip.setStyleSheet("QWidget#ReaderStrip { background: #FFFAF6; }")
        self.strip_layout = QVBoxLayout(self.strip)
        self.strip_layout.setContentsMargins(0, 0, 0, 0)
        self.strip_layout.setSpacing(2)
        self.strip_layout.addStretch(1)
        self.scroll.setWidget(self.strip)
        self.scroll.verticalScrollBar().valueChanged.connect(self._ensure_visible)
        self.scroll.viewport().installEventFilter(self)
        self.stack.addWidget(self.scroll)

        self.error_page = QWidget()
        el = QVBoxLayout(self.error_page)
        el.setAlignment(Qt.AlignCenter)
        el.setSpacing(12)
        self.error_label = label("无法在线阅读", "h3")
        self.error_label.setStyleSheet("color: #D9534F;")
        self.error_detail = label("", "muted", wrap=True)
        self.error_detail.setMaximumWidth(620)
        self.error_detail.setAlignment(Qt.AlignCenter)
        self.retry_btn = text_button("重新加载", "refresh", cls="primary")
        self.retry_btn.clicked.connect(self._retry)
        self.error_cache_btn = text_button("打开本地缓存", "folder", cls="ghost")
        self.error_cache_btn.clicked.connect(self._open_cache)
        self.error_download_btn = text_button("下载本章到本地", "download", cls="soft")
        self.error_download_btn.clicked.connect(self._download_chapter)
        el.addWidget(self.error_label, 0, Qt.AlignHCenter)
        el.addWidget(self.error_detail, 0, Qt.AlignHCenter)
        actions = QHBoxLayout()
        actions.addStretch(1)
        actions.addWidget(self.retry_btn)
        actions.addWidget(self.error_cache_btn)
        actions.addWidget(self.error_download_btn)
        actions.addStretch(1)
        el.addLayout(actions)
        self.stack.addWidget(self.error_page)
        self.paged_view = PagedReaderView(self.ctx, self)
        self.paged_view.page_changed.connect(self._on_paged_changed)
        self.paged_view.zoom_changed.connect(
            lambda value: self.zoom_label.setText(f"{int(value * 100)}%")
        )
        self.stack.addWidget(self.paged_view)
        root.addWidget(self.stack, 1)

        footer = QFrame()
        self.footer = footer
        footer.setObjectName("ReaderFooter")
        footer.setStyleSheet(
            "QFrame#ReaderFooter { background: #FFFDFB; border-top: 1px solid #F5EBE4; }"
        )
        footer.setFixedHeight(44)
        fl = QHBoxLayout(footer)
        fl.setContentsMargins(16, 6, 16, 6)
        fl.setSpacing(10)
        self.progress_label = label("第 0 / 0 页", "muted")
        fl.addWidget(self.progress_label)
        fl.addStretch(1)
        zoom_out = text_button("−", cls="ghost")
        zoom_out.setFixedWidth(28)
        zoom_out.clicked.connect(self.zoom_out)
        self.zoom_label = label(f"{int(self._zoom * 100)}%", "dim")
        self.zoom_label.setFixedWidth(42)
        self.zoom_label.setAlignment(Qt.AlignCenter)
        zoom_in = text_button("+", cls="ghost")
        zoom_in.setFixedWidth(28)
        zoom_in.clicked.connect(self.zoom_in)
        self.fullscreen_btn = text_button("全屏", "maximize", cls="ghost")
        self.fullscreen_btn.clicked.connect(self._toggle_fullscreen)
        fl.addWidget(zoom_out)
        fl.addWidget(self.zoom_label)
        fl.addWidget(zoom_in)
        fl.addWidget(self.fullscreen_btn)
        self.hint_label = label("", "dim")
        fl.addWidget(self.hint_label)
        self._update_footer_hint()
        root.addWidget(footer)

    def _update_footer_hint(self) -> None:
        if self._read_mode == "page":
            self.hint_label.setText("←→ / 点击左右 翻页  Ctrl+滚轮 缩放  Esc 返回")
        else:
            self.hint_label.setText("↑↓ 滚动  ←→ 切章  Ctrl+滚轮 缩放  Esc 返回")

    def _install_shortcuts(self) -> None:
        self._shortcuts = []
        shortcuts = (
            ("Up", self._nav_up),
            ("Down", self._nav_down),
            ("PageUp", self._nav_page_up),
            ("PageDown", self._nav_page_down),
            ("Home", self._nav_home),
            ("End", self._nav_end),
            ("Left", self._nav_left),
            ("Right", self._nav_right),
            ("Space", self._nav_page_down),
            ("Ctrl+=", self.zoom_in),
            ("Ctrl++", self.zoom_in),
            ("Ctrl+-", self.zoom_out),
            ("Ctrl+0", self.reset_zoom),
            ("F11", self._toggle_fullscreen),
        )
        for sequence, callback in shortcuts:
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(callback)
            self._shortcuts.append(shortcut)

    def _nav_up(self) -> None:
        if self._read_mode == "page":
            self.paged_view.prev_page()
        else:
            self._scroll_by(-140)

    def _nav_down(self) -> None:
        if self._read_mode == "page":
            self.paged_view.next_page()
        else:
            self._scroll_by(140)

    def _nav_page_up(self) -> None:
        if self._read_mode == "page":
            self.paged_view.prev_page()
        else:
            self._scroll_by(-max(240, self.scroll.viewport().height() - 80))

    def _nav_page_down(self) -> None:
        if self._read_mode == "page":
            self.paged_view.next_page()
        else:
            self._scroll_by(max(240, self.scroll.viewport().height() - 80))

    def _nav_home(self) -> None:
        if self._read_mode == "page":
            self.paged_view.goto(0)
        else:
            self.scroll.animate_to(0)

    def _nav_end(self) -> None:
        if self._read_mode == "page":
            self.paged_view.goto(self.paged_view.total - 1)
        else:
            self.scroll.animate_to(self.scroll.verticalScrollBar().maximum())

    def _nav_left(self) -> None:
        if self._read_mode == "page":
            self.paged_view.prev_page()
        else:
            self.change_chapter(-1)

    def _nav_right(self) -> None:
        if self._read_mode == "page":
            self.paged_view.next_page()
        else:
            self.change_chapter(1)

    # ------------------------------------------------------------------
    def open(
        self,
        album: AlbumDetail,
        chapter_index: int,
        initial_position: tuple[int, int] | None = None,
    ) -> None:
        if not album.chapters:
            return
        index = max(0, min(len(album.chapters) - 1, int(chapter_index)))
        if self._token:
            self.upscale.cancel_token(self._token)
            self._token = ""
        self._detach_session()
        self._token = uuid.uuid4().hex
        self._initial_position = initial_position
        self._options = UpscaleOptions.from_online_settings(self.ctx.settings)
        self.album = album
        self.chapter_index = index
        self.chapter = album.chapters[index]
        self.total = 0
        self.loaded_count = 0
        self._upscaled_count = 0
        self._upscaled_done.clear()
        self._fit_whole = not bool(self.ctx.settings.get("reader_zoom_custom", False))
        if self._fit_whole:
            self._zoom = 1.0
        else:
            self._zoom = float(self.ctx.settings.get("reader_zoom", 1.0) or 1.0)
        self.zoom_label.setText(f"{int(self._zoom * 100)}%")
        paged_zoom = 1.0 if self._fit_whole else self._zoom
        self.paged_view.set_zoom(paged_zoom, persist=False, emit=False)
        self.read_mode_control.blockSignals(True)
        self.read_mode_control.set_value(self._read_mode)
        self.read_mode_control.blockSignals(False)
        self._update_footer_hint()
        self._clear_pages()
        self.title_label.setText(self.chapter.display_name)
        self.subtitle_label.setText(
            f"{album.display_title}    ·    第 {index + 1} / {len(album.chapters)} 话"
        )
        self.progress_label.setText("已加载 0 / 0 页")
        self.status_label.setText("正在加载章节…")
        online_model = str(self.ctx.settings.get("online_sr_model", self._options.model))
        model_ok = online_model != "none" and self.upscale.available(self._options)
        preferred = str(self.ctx.settings.get("online_sr_mode", "sr"))
        mode = "sr" if preferred == "sr" and model_ok else "original"
        self._sr_enabled = mode == "sr"
        self.mode_control.blockSignals(True)
        self.mode_control.set_value(mode)
        self.mode_control.blockSignals(False)
        self._set_sr_button_enabled(model_ok, online_model)
        self._downloading = False
        self.download_btn.setEnabled(True)
        self.download_btn.setText("下载本章")
        self.stack.setCurrentWidget(self.loading_page)
        self.spinner.start()
        self.loading_label.setText("正在加载章节图片…")
        self.prev_chapter_btn.setEnabled(index > 0)
        self.next_chapter_btn.setEnabled(index < len(album.chapters) - 1)
        self.scroll.verticalScrollBar().setValue(0)
        self.session = ReaderSession(self.ctx, album, self.chapter)
        self.session.meta_ready.connect(self._on_meta)
        self.session.page_ready.connect(self._on_page_ready)
        self.session.page_failed.connect(self._on_page_failed)
        self.session.failed.connect(self._on_session_failed)
        self.session.start()
        self.chapter_changed.emit(index)
        self.setFocus(Qt.OtherFocusReason)

    def _detach_session(self) -> None:
        session = self.session
        if session is None:
            return
        for signal, slot in (
            (session.meta_ready, self._on_meta),
            (session.page_ready, self._on_page_ready),
            (session.page_failed, self._on_page_failed),
            (session.failed, self._on_session_failed),
        ):
            try:
                signal.disconnect(slot)
            except Exception:
                pass
        session.stop()
        self.session = None

    def stop(self) -> None:
        self._set_fullscreen(False)
        if self._token:
            self.upscale.cancel_token(self._token)
            self._token = ""
        self._detach_session()
        self._clear_pages()
        self.total = 0
        self.loaded_count = 0

    def _clear_pages(self) -> None:
        for page in self.pages:
            page.setParent(None)
            page.deleteLater()
        self.pages.clear()
        while self.strip_layout.count():
            item = self.strip_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self.strip_layout.addStretch(1)
        self.paged_view.set_paths([], 0, emit=False)

    def _on_meta(self, total: int) -> None:
        self.total = total
        self.loaded_count = 0
        self._clear_pages()
        width = max(320, self.scroll.viewport().width())
        for index in range(total):
            page = StripPage(index, self.strip)
            page.set_enhanced_only(self._sr_enabled)
            page.set_use_enhanced(self._sr_enabled)
            page.set_view_width(width)
            self.strip_layout.insertWidget(self.strip_layout.count() - 1, page)
            self.pages.append(page)
        start_index = self._initial_position[0] if self._initial_position else 0
        self._paged_index = start_index
        self._sync_paged_paths(index=start_index, emit=False)
        self.stack.setCurrentWidget(self.paged_view if self._read_mode == "page" else self.scroll)
        self.spinner.stop()
        self._update_progress_labels()
        QTimer.singleShot(0, self._reflow)
        QTimer.singleShot(0, self._ensure_visible)
        QTimer.singleShot(350, self._apply_initial_position)
        QTimer.singleShot(1400, self._apply_initial_position)
        if self.session is not None:
            self.session.request_all()
            if self._read_mode == "page":
                self._request_paged_neighbors()

    def _on_page_ready(self, index: int, path: str) -> None:
        if not (0 <= index < len(self.pages)):
            return
        self.pages[index].set_path(path)
        if index == 0 and self._read_mode == "strip":
            self._apply_fit_zoom()
        self.loaded_count = min(self.total, self.loaded_count + 1)
        if self._read_mode == "page":
            self.paged_view.set_path(index, self._display_path_for_page(self.pages[index]))
            self._request_paged_neighbors()
        else:
            self._ensure_visible()
        self._update_progress_labels()

    def _on_page_failed(self, index: int, message: str) -> None:
        if 0 <= index < len(self.pages):
            self.pages[index].set_error(message)
        if self._read_mode == "page" and index == self.paged_view.current_index:
            self.paged_view.set_message(message)
        self._update_progress_labels(f"第 {index + 1} 页加载失败")

    def _on_session_failed(self, message: str) -> None:
        self.spinner.stop()
        self.error_label.setText("无法在线阅读")
        self.error_detail.setText(message)
        self.stack.setCurrentWidget(self.error_page)
        self.status_label.setText("加载失败")

    def _retry(self) -> None:
        self.stack.setCurrentWidget(self.loading_page)
        self.spinner.start()
        self.loading_label.setText("正在重新加载章节…")
        if self.session is not None:
            self.session.restart()

    # -- reading mode: strip vs. single-page ----------------------------
    def _display_path_for_page(self, page: StripPage) -> str:
        if self._sr_enabled:
            return page.enhanced_path or ("" if page._enhanced_only else (page.path or ""))
        return page.path or ""

    def _sync_paged_paths(self, index: int | None = None, *, emit: bool = True) -> None:
        paths = [self._display_path_for_page(page) for page in self.pages]
        if index is None:
            index = self.paged_view.current_index
        self.paged_view.set_paths(paths, index, emit=emit)

    def _show_active_view(self) -> None:
        current = self.stack.currentWidget()
        if current is self.loading_page or current is self.error_page:
            return
        target = self.paged_view if self._read_mode == "page" else self.scroll
        if current is not target:
            self.stack.setCurrentWidget(target)
            self.setFocus(Qt.OtherFocusReason)

    def _set_read_mode(self, mode: str) -> None:
        if mode not in ("strip", "page") or mode == self._read_mode:
            return
        position = self.position() if self.pages else None
        self._read_mode = mode
        self.ctx.settings.set("reader_mode", mode)
        self.read_mode_control.blockSignals(True)
        self.read_mode_control.set_value(mode)
        self.read_mode_control.blockSignals(False)
        self._update_footer_hint()
        target_index = position[0] if position else self.paged_view.current_index
        self._paged_index = target_index
        self._sync_paged_paths(index=target_index, emit=False)
        self._show_active_view()
        self._update_progress_labels()
        if mode == "page":
            if self._fullscreen:
                self.paged_view.control_bar.hide()
            self._request_paged_neighbors()
            if self.pages:
                self.position_changed.emit(target_index, 0)
        else:
            self._reflow()
            if position:
                QTimer.singleShot(30, lambda: self.restore_position(*position))
            self._ensure_visible()

    def _on_paged_changed(self, index: int, total: int) -> None:
        self._paged_index = index
        if self._read_mode != "page":
            return
        self._update_progress_labels()
        self._request_paged_neighbors()
        self.position_changed.emit(index, 0)

    def _request_paged_neighbors(self) -> None:
        if self._read_mode != "page" or self.session is None or not self.pages:
            return
        current = self.paged_view.current_index
        for offset in (0, 1, -1, 2, -2):
            index = current + offset
            if 0 <= index < len(self.pages) and not self.pages[index].path:
                self.session.request(index, priority=True)

    def _update_progress_labels(self, status_override: str = "") -> None:
        if self._read_mode == "page":
            total = self.paged_view.total or self.total
            current = self.paged_view.current_index
            self.progress_label.setText(
                f"第 {current + 1} / {total} 页" if total else "第 0 / 0 页"
            )
        else:
            self.progress_label.setText(f"已加载 {self.loaded_count} / {self.total} 页")
        if status_override:
            self.status_label.setText(status_override)
        elif self._read_mode == "page" and self.total:
            self.status_label.setText(f"正在加载 {self.loaded_count}/{self.total} 页…")
        elif self._sr_enabled:
            self.status_label.setText(f"超分图片 {self._upscaled_count}/{self.total} 页")
        elif self.loaded_count >= self.total and self.total:
            self.status_label.setText("全部页面已加载")
        else:
            self.status_label.setText(f"正在加载 {self.loaded_count}/{self.total} 页…")

    def _download_chapter(self) -> None:
        if not self.album or not self.album.chapters:
            return
        if self._downloading:
            self.ctx.toast("本章已经在下载队列中", "info")
            return
        count = self.ctx.downloads.enqueue(
            self.album.id, self.album.title, [self.album.chapters[self.chapter_index]], notify=False
        )
        if count:
            self._downloading = True
            self.ctx.toast("已加入下载队列，可在下载中心查看进度", "success")
            self.download_btn.setText("已加入队列")
        else:
            self.ctx.toast("本章已经在下载队列中", "info")

    def _open_cache(self) -> None:
        if not self.album or not self.album.chapters:
            return
        try:
            cache_dir = CACHE_DIR / "reader" / self.album.chapters[self.chapter_index].photo_id
            cache_dir.mkdir(parents=True, exist_ok=True)
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(cache_dir)))
        except Exception as exc:
            self.ctx.toast(f"无法打开缓存目录：{exc}", "error")

    def change_chapter(self, delta: int) -> None:
        if not self.album or not self.album.chapters:
            return
        target = self.chapter_index + (1 if delta > 0 else -1)
        if target < 0:
            self.ctx.toast("已经是第一章", "info")
            return
        if target >= len(self.album.chapters):
            self.ctx.toast("已经是最后一章", "info")
            return
        self.open(self.album, target)

    def _request_upscale(self, page: StripPage, *, priority: bool = False) -> None:
        if not self._sr_enabled or not self.upscale.available(self._options) or not page.path:
            return
        photo_id = self.chapter.photo_id if self.chapter else ""
        if not photo_id:
            return
        self.upscale.request(
            self._token,
            photo_id,
            page.index,
            page.path,
            self._options,
            priority=priority,
        )

    def _set_sr_button_enabled(self, enabled: bool, model_key: str = "") -> None:
        button = self.mode_control._buttons.get("sr")
        if button is not None:
            button.setEnabled(bool(enabled))
            if model_key == "none":
                button.setToolTip("设置中已选择“不使用模型”")
            elif not enabled:
                button.setToolTip("当前超分模型不可用")
            else:
                button.setToolTip("加载超分后的图片")

    def _on_mode_changed(self, mode: str) -> None:
        # Pick up model/scale changes made on the settings page since opening.
        self._options = UpscaleOptions.from_online_settings(self.ctx.settings)
        if mode == "sr":
            online_model = str(self.ctx.settings.get("online_sr_model", self._options.model))
            if online_model == "none" or not self.upscale.available(self._options):
                self.ctx.toast("设置中未启用超分模型，已保持原图模式", "warning")
                self.mode_control.blockSignals(True)
                self.mode_control.set_value("original")
                self.mode_control.blockSignals(False)
                return
        if mode == self._mode_value():
            return
        self._sr_enabled = mode == "sr"
        self.ctx.settings.set("online_sr_mode", mode)
        if self._token:
            self.upscale.cancel_token(self._token)
        self._token = uuid.uuid4().hex
        self._upscaled_count = 0
        self._upscaled_done.clear()
        for page in self.pages:
            page.set_enhanced_only(self._sr_enabled)
            page.set_use_enhanced(self._sr_enabled)
            page.release()
        if self._read_mode == "page":
            self._sync_paged_paths()
            self._request_paged_neighbors()
            if self._sr_enabled:
                self.status_label.setText("正在加载超分图片…")
            else:
                self.status_label.setText("原图模式")
        else:
            if self._sr_enabled:
                self.status_label.setText("正在加载超分图片…")
            else:
                self.status_label.setText("原图模式")
            self._ensure_visible()

    def _mode_value(self) -> str:
        return "sr" if self._sr_enabled else "original"

    def position(self) -> tuple[int, int]:
        if self._read_mode == "page":
            return self.paged_view.current_index, 0
        return self._position()

    def _position(self) -> tuple[int, int]:
        if not self.pages:
            return 0, 0
        top = self.scroll.verticalScrollBar().value()
        for page in self.pages:
            y = page.y()
            if y <= top < y + page.height():
                return page.index, max(0, top - y)
        if top <= 0:
            return 0, 0
        return len(self.pages) - 1, 0

    def _schedule_position(self) -> None:
        if self.pages and self._read_mode == "strip":
            self._position_timer.start()

    def _emit_position(self) -> None:
        if self.pages:
            self.position_changed.emit(*self.position())

    def restore_position(self, page_index: int, offset: int) -> None:
        if not self.pages:
            return
        page_index = max(0, min(len(self.pages) - 1, int(page_index)))
        if self._read_mode == "page":
            self.paged_view.goto(page_index, emit=False)
            return
        try:
            page = self.pages[page_index]
            bar = self.scroll.verticalScrollBar()
            bar.setValue(max(0, min(bar.maximum(), page.y() + max(0, int(offset)))))
        except RuntimeError:
            # The chapter may have been switched before a deferred restore ran.
            return

    def _apply_initial_position(self) -> None:
        if not self._initial_position or not self.pages:
            return
        page_index, offset = self._initial_position
        self.restore_position(page_index, offset)
        self._initial_position = None

    def _on_upscaled(self, token: str, index: int, path: str) -> None:
        if token != self._token or not (0 <= index < len(self.pages)):
            return
        page = self.pages[index]
        page.set_enhanced(path)
        if self._sr_enabled and index not in self._upscaled_done:
            self._upscaled_done.add(index)
            self._upscaled_count = len(self._upscaled_done)
            self.status_label.setText(f"超分图片 {self._upscaled_count}/{self.total} 页")
        if self._read_mode == "page":
            if self._sr_enabled:
                self.paged_view.set_path(index, path)
            self._request_paged_neighbors()
        elif self._is_visible(page):
            self._ensure_visible()

    def _on_upscale_failed(self, token: str, index: int, message: str) -> None:
        if token != self._token:
            return
        self.status_label.setText(f"第 {index + 1} 页超分失败，显示原图")
        if 0 <= index < len(self.pages):
            page = self.pages[index]
            page.set_enhanced_only(False)
            page.set_use_enhanced(False)
            if self._read_mode == "page":
                self.paged_view.set_path(index, self._display_path_for_page(page))
                page.ensure_loaded()
            else:
                page.ensure_loaded()

    def _on_upscale_unavailable(self, message: str) -> None:
        self._sr_enabled = False
        self.ctx.settings.set("online_sr_mode", "original")
        self.mode_control.blockSignals(True)
        self.mode_control.set_value("original")
        self.mode_control.blockSignals(False)
        self._set_sr_button_enabled(False)
        for page in self.pages:
            page.set_enhanced_only(False)
            page.set_use_enhanced(False)
            page.release()
        if self.pages:
            if self._read_mode == "page":
                self._sync_paged_paths()
            else:
                self._ensure_visible()
        self.ctx.toast(message, "warning", 3500)

    def _is_visible(self, page: StripPage) -> bool:
        top = self.scroll.verticalScrollBar().value()
        height = self.scroll.viewport().height()
        y = page.y()
        return y + page.height() >= top and y <= top + height

    def _scroll_by(self, amount: int) -> None:
        self.scroll.animate_by(int(amount))

    def _apply_fit_zoom(self) -> None:
        """Fit the first full image on initial entry (portrait gets side margins)."""
        if not self._fit_whole or not self.pages:
            return
        size = self.pages[0].image_size()
        if size is None or size.width() <= 0 or size.height() <= 0:
            return
        viewport = self.scroll.viewport()
        vw = max(320, viewport.width())
        vh = max(320, viewport.height())
        target = min(1.0, (vh * size.width()) / (vw * size.height()))
        target = max(0.35, min(1.0, round(target, 2)))
        if abs(target - self._zoom) >= 0.005:
            self.set_zoom(target, persist=False)

    def _reflow(self) -> None:
        self._reflow_pending = False
        if self._read_mode == "page":
            return
        self._apply_fit_zoom()
        position = self.position() if self.pages else None
        viewport = max(320, self.scroll.viewport().width())
        page_width = max(220, int(viewport * self._zoom))
        content_width = max(viewport, page_width)
        self.strip.setFixedWidth(content_width)
        left = max(0, (content_width - page_width) // 2)
        right = max(0, content_width - page_width - left)
        self.strip_layout.setContentsMargins(left, 0, right, 0)
        for page in self.pages:
            page.set_view_width(page_width)
        self.strip.setFixedHeight(max(self.scroll.viewport().height(), self.strip_layout.sizeHint().height()))
        QTimer.singleShot(0, self._ensure_visible)
        if position:
            QTimer.singleShot(30, lambda: self.restore_position(*position))

    def zoom_in(self) -> None:
        if self._read_mode == "page":
            self.paged_view.zoom_in()
        else:
            self.set_zoom(self._zoom * 1.15)

    def zoom_out(self) -> None:
        if self._read_mode == "page":
            self.paged_view.zoom_out()
        else:
            self.set_zoom(self._zoom / 1.15)

    def reset_zoom(self) -> None:
        if self._read_mode == "page":
            self.paged_view.reset_zoom()
        else:
            self.set_zoom(1.0)

    def set_zoom(self, value: float, *, persist: bool = True) -> None:
        if self._read_mode == "page":
            self.paged_view.set_zoom(value, persist=persist)
            self.zoom_label.setText(f"{int(self.paged_view.zoom_factor * 100)}%")
            return
        value = max(0.35, min(3.0, round(float(value), 2)))
        if abs(value - self._zoom) < 0.005:
            if persist:
                self._save_zoom(value)
            return
        position = self.position() if self.pages else None
        self._zoom = value
        self.zoom_label.setText(f"{int(value * 100)}%")
        if persist:
            self._save_zoom(value)
        self._reflow_pending = True
        self._reflow()
        if position:
            QTimer.singleShot(30, lambda: self.restore_position(*position))

    def _save_zoom(self, value: float) -> None:
        """Remember a user-chosen zoom for the next time the reader opens."""
        self._fit_whole = False
        self.ctx.settings.set("reader_zoom_custom", True)
        self.ctx.settings.set("reader_zoom", float(value))
        self.ctx.settings.save()

    def _on_zoom_wheel(self, delta: int) -> None:
        if delta > 0:
            self.zoom_in()
        elif delta < 0:
            self.zoom_out()

    def _toggle_fullscreen(self) -> None:
        self._set_fullscreen(not self._fullscreen)

    def _set_fullscreen(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if enabled == self._fullscreen:
            return
        self._fullscreen = enabled
        if enabled:
            self._fullscreen_chrome.enter()
            self.fullscreen_btn.setText("退出全屏")
            self.ctx.window.set_reader_fullscreen(True)
        else:
            self._fullscreen_chrome.exit()
            self.fullscreen_btn.setText("全屏")
            self.ctx.window.set_reader_fullscreen(False)

    def is_fullscreen(self) -> bool:
        return bool(self._fullscreen)

    def on_fullscreen_cancelled(self) -> None:
        """Main window exited fullscreen without going through this pane."""
        if not self._fullscreen:
            return
        self._fullscreen = False
        self._fullscreen_chrome.exit()
        self.fullscreen_btn.setText("全屏")

    def _ensure_visible(self) -> None:
        if not self.pages or self._read_mode == "page":
            return
        top = self.scroll.verticalScrollBar().value()
        height = self.scroll.viewport().height()
        margin = int(height * 1.5)
        low = top - margin
        high = top + height + margin
        for page in self.pages:
            y = page.y()
            if y + page.height() >= low and y <= high:
                page.ensure_loaded()
                self._request_upscale(page, priority=True)
            else:
                page.release()

    def eventFilter(self, obj, event) -> bool:
        if obj is self.scroll.viewport() and event.type() == QEvent.Wheel:
            if event.modifiers() & Qt.ControlModifier:
                self._on_zoom_wheel(event.angleDelta().y())
                event.accept()
                return True
        if obj is self.scroll.viewport() and event.type() in (QEvent.Resize, QEvent.Show):
            if not self._reflow_pending:
                self._reflow_pending = True
                QTimer.singleShot(60, self._reflow)
        return super().eventFilter(obj, event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if not self._reflow_pending:
            self._reflow_pending = True
            QTimer.singleShot(60, self._reflow)
