"""Reading page: local downloads, online reading history and local upscaling."""
from __future__ import annotations

import hashlib
import os
import re
import time
import uuid
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QSize, QThread, QTimer, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QImage, QImageReader, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..config import CACHE_DIR
from ..context import AppContext
from ..reading_history import ReadingHistoryEntry
from ..theme import ACCENT, GREEN, icon
from ..upscale import (
    MODEL_ORDER,
    MODEL_SPECS,
    SuperResolutionRunner,
    UpscaleOptions,
    UpscaleService,
    model_label,
)
from ..widgets.base import (
    ClickableFrame,
    CoverLabel,
    SegmentedControl,
    icon_button,
    label,
    text_button,
)
from ..widgets.feedback import EmptyState, PageHeader, SectionHeader
from ..widgets.fullscreen import FullscreenChrome
from ..widgets.layout import FlowLayout
from ..widgets.paged_reader import PagedReaderView
from ..workers import run_async
from .reader import SmoothScrollArea, StripPage

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}
UPSCALE_EXTS = {".jpg": "jpg", ".jpeg": "jpg", ".png": "png", ".webp": "webp"}
MAX_LOCAL_IMAGES = 600


def _natural_key(path: Path):
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", path.name)]


def _scan_images(folder: Path, limit: int = MAX_LOCAL_IMAGES) -> list[Path]:
    result: list[Path] = []
    try:
        for root, dirs, files in os.walk(folder):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for name in files:
                if Path(name).suffix.lower() in IMAGE_EXTS:
                    result.append(Path(root) / name)
                    if len(result) >= limit:
                        return sorted(result, key=_natural_key)
    except Exception:
        pass
    return sorted(result, key=_natural_key)


def _read_thumbnail(path: Path, size: QSize) -> QImage:
    reader = QImageReader(str(path))
    reader.setAutoTransform(True)
    source = reader.size()
    if source.isValid():
        scaled = source.scaled(size, Qt.KeepAspectRatio)
        reader.setScaledSize(scaled)
    return reader.read()


def _clear_layout(layout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.setParent(None)
            widget.deleteLater()
        elif item.layout() is not None:
            _clear_layout(item.layout())


class LocalImageCard(ClickableFrame):
    selected = Signal(Path)

    def __init__(self, path: Path, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.path = path
        self.setProperty("card", "soft")
        self.setFixedWidth(170)
        self.setStyleSheet(
            "QFrame { background: #FFFFFF; border: 1px solid #F5EBE4; border-radius: 12px; }"
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(9, 9, 9, 9)
        layout.setSpacing(7)
        self.cover = CoverLabel(150, 200, 9, clickable=False)
        self.cover.set_cover(None)
        layout.addWidget(self.cover, 0, Qt.AlignHCenter)
        name = label(path.stem, "h3")
        name.setStyleSheet("font-size: 12px;")
        name.setWordWrap(False)
        metrics = name.fontMetrics()
        name.setText(metrics.elidedText(path.stem, Qt.ElideMiddle, 148))
        layout.addWidget(name)
        folder = label(path.parent.name or str(path.parent), "dim")
        folder.setStyleSheet("font-size: 10px;")
        folder.setText(folder.fontMetrics().elidedText(path.parent.name, Qt.ElideMiddle, 148))
        layout.addWidget(folder)
        self.cover.clicked.connect(lambda: self.selected.emit(self.path))
        self.clicked.connect(lambda: self.selected.emit(self.path))
        for child in (name, folder):
            child.installEventFilter(self)

    def eventFilter(self, obj, event) -> bool:
        if event.type() == QEvent.MouseButtonRelease:
            self.selected.emit(self.path)
            return True
        return super().eventFilter(obj, event)

    def set_thumbnail(self, image: QImage) -> None:
        self.cover.set_cover(QPixmap.fromImage(image))


class HistoryCard(ClickableFrame):
    selected = Signal(object)

    def __init__(self, entry: ReadingHistoryEntry, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.entry = entry
        self.setProperty("card", "soft")
        self.setFixedHeight(128)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 12, 14, 12)
        layout.setSpacing(14)
        self.cover = CoverLabel(78, 104, 9, clickable=False)
        self.cover.load(entry.album_id)
        layout.addWidget(self.cover)
        col = QVBoxLayout()
        col.setSpacing(5)
        title = label(entry.title, "h3")
        title.setStyleSheet("font-size: 15px;")
        title.setWordWrap(False)
        title.setText(title.fontMetrics().elidedText(entry.title, Qt.ElideRight, 600))
        col.addWidget(title)
        if getattr(entry, "chapter_photo_id", ""):
            chapter_text = f"上次阅读：{entry.chapter_title}"
            progress_text = (
                f"第 {entry.page_index + 1} 页附近  ·  {entry.updated_text}"
            )
        else:
            chapter_text = "来自账号观看历史" + (
                "  ·  点击查看作品"
                if getattr(entry, "source", "local") == "account"
                else ""
            )
            progress_text = f"同步时间：{entry.updated_text}"
        chapter = label(chapter_text, "muted")
        chapter.setStyleSheet("font-size: 12px;")
        col.addWidget(chapter)
        progress = label(progress_text, "dim")
        progress.setStyleSheet("font-size: 11px;")
        col.addWidget(progress)
        col.addStretch(1)
        layout.addLayout(col, 1)
        arrow = QLabel()
        arrow.setPixmap(icon("chevron_right", "#A28571", 14).pixmap(14, 14))
        layout.addWidget(arrow)
        self.clicked.connect(lambda: self.selected.emit(self.entry))
        for child in (title, chapter, progress, arrow, self.cover):
            child.installEventFilter(self)

    def eventFilter(self, obj, event) -> bool:
        if event.type() == QEvent.MouseButtonRelease:
            self.selected.emit(self.entry)
            return True
        return super().eventFilter(obj, event)


class LocalReaderPane(QWidget):
    back_requested = Signal()

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.folder: Path | None = None
        self.paths: list[Path] = []
        self.pages: list[StripPage] = []
        self._token = ""
        self._photo_id = ""
        self._options = UpscaleOptions.from_settings(ctx.settings)
        self._ai_enabled = False
        self._upscaled_count = 0
        self._upscaled_done: set[int] = set()
        self._start_index = 0
        self._fit_whole = not bool(ctx.settings.get("reader_zoom_custom", False))
        self._zoom = (
            float(ctx.settings.get("reader_zoom", 1.0) or 1.0)
            if not self._fit_whole else 1.0
        )
        self._read_mode = str(ctx.settings.get("reader_mode", "strip") or "strip")
        if self._read_mode not in ("strip", "page"):
            self._read_mode = "strip"
        self._fullscreen = False
        self.upscale = UpscaleService.instance()
        self.upscale.page_ready.connect(self._on_upscaled)
        self.upscale.page_failed.connect(self._on_upscale_failed)
        self.upscale.unavailable.connect(self._on_upscale_unavailable)
        self._build()
        self._fullscreen_chrome = FullscreenChrome(
            self.topbar, self.footer, self.paged_view.control_bar
        )
        self._install_shortcuts()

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
        bar.setFixedHeight(62)
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(16, 8, 16, 8)
        bl.setSpacing(9)
        back = text_button("返回列表", "back", cls="ghost")
        back.clicked.connect(self.back_requested)
        bl.addWidget(back)
        title_col = QVBoxLayout()
        title_col.setSpacing(1)
        self.title_label = label("", "h3")
        self.title_label.setStyleSheet("font-size: 15px;")
        self.subtitle_label = label("", "dim")
        title_col.addWidget(self.title_label)
        title_col.addWidget(self.subtitle_label)
        bl.addLayout(title_col)
        bl.addStretch(1)
        self.status_label = label("", "muted")
        bl.addWidget(self.status_label)
        self.read_mode_control = SegmentedControl([("连贯", "strip"), ("翻页", "page")])
        self.read_mode_control.setToolTip("连贯阅读：长条滚动；翻页阅读：单图显示，左右翻页")
        self.read_mode_control.set_value(self._read_mode)
        self.read_mode_control.changed.connect(self._set_read_mode)
        bl.addWidget(self.read_mode_control)
        self.ai_btn = text_button("AI 超分", "sparkles", cls="soft")
        self.ai_btn.setCheckable(True)
        self.ai_btn.setStyleSheet(
            "QPushButton { background: rgba(232,132,60,0.10); border: 1px solid rgba(232,132,60,0.24);"
            " color: #CC7435; border-radius: 10px; padding: 7px 12px; }"
            "QPushButton:checked { background: rgba(232, 132, 60,0.17); border: 1px solid rgba(232, 132, 60,0.5);"
            " color: #CC7435; }"
        )
        self.ai_btn.toggled.connect(self._toggle_ai)
        bl.addWidget(self.ai_btn)
        self.model_combo = QComboBox()
        self.model_combo.setFixedWidth(250)
        self.model_combo.setToolTip("阅读超分模型；倍率/分块/TTA 在设置页调整")
        for key in MODEL_ORDER:
            self.model_combo.addItem(model_label(key), key)
        self.model_combo.currentIndexChanged.connect(self._on_model_changed)
        bl.addWidget(self.model_combo)
        self.open_btn = icon_button("folder", "在文件管理器中打开", size=15, button_size=32)
        self.open_btn.clicked.connect(self._open_folder)
        bl.addWidget(self.open_btn)
        root.addWidget(bar)

        self.stack = QStackedWidget()
        self.scroll = SmoothScrollArea()
        self.scroll.setWidgetResizable(False)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.scroll.zoom_requested.connect(self._on_zoom_wheel)
        self.scroll.setStyleSheet("QScrollArea { background: #FFFAF6; border: none; }")
        self.scroll.verticalScrollBar().valueChanged.connect(self._on_scroll)
        self.strip = QWidget()
        self.strip.setObjectName("ReaderStrip")
        self.strip.setStyleSheet("QWidget#ReaderStrip { background: #FFFAF6; }")
        self.strip_layout = QVBoxLayout(self.strip)
        self.strip_layout.setContentsMargins(0, 0, 0, 0)
        self.strip_layout.setSpacing(2)
        self.scroll.setWidget(self.strip)
        self.scroll.viewport().installEventFilter(self)
        self.stack.addWidget(self.scroll)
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
        footer.setFixedHeight(42)
        fl = QHBoxLayout(footer)
        fl.setContentsMargins(16, 6, 16, 6)
        self.progress_label = label("", "muted")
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
            self.hint_label.setText("↑↓ 滚动  Ctrl+滚轮 缩放  Esc 返回")

    def _install_shortcuts(self) -> None:
        self._shortcuts = []
        for sequence, callback in (
            ("Up", self._nav_up),
            ("Down", self._nav_down),
            ("PageUp", self._nav_page_up),
            ("PageDown", self._nav_page_down),
            ("Home", self._nav_home),
            ("End", self._nav_end),
            ("Left", self._nav_prev_page),
            ("Right", self._nav_next_page),
            ("Space", self._nav_page_down),
            ("Ctrl+=", self.zoom_in),
            ("Ctrl++", self.zoom_in),
            ("Ctrl+-", self.zoom_out),
            ("Ctrl+0", self.reset_zoom),
            ("F11", self._toggle_fullscreen),
        ):
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(callback)
            self._shortcuts.append(shortcut)

    def _nav_up(self) -> None:
        if self._read_mode == "page":
            self.paged_view.prev_page()
        else:
            self.scroll.animate_by(-140)

    def _nav_down(self) -> None:
        if self._read_mode == "page":
            self.paged_view.next_page()
        else:
            self.scroll.animate_by(140)

    def _nav_page_up(self) -> None:
        if self._read_mode == "page":
            self.paged_view.prev_page()
        else:
            self.scroll.animate_by(-max(240, self.scroll.viewport().height() - 80))

    def _nav_page_down(self) -> None:
        if self._read_mode == "page":
            self.paged_view.next_page()
        else:
            self.scroll.animate_by(max(240, self.scroll.viewport().height() - 80))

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

    def _nav_prev_page(self) -> None:
        self.paged_view.prev_page()

    def _nav_next_page(self) -> None:
        self.paged_view.next_page()

    def open(self, folder: Path, paths: list[Path], start_index: int) -> None:
        if not paths:
            return
        if self._token:
            self.upscale.cancel_token(self._token)
        self._token = uuid.uuid4().hex
        self._upscaled_count = 0
        self._upscaled_done.clear()
        self._fit_whole = not bool(self.ctx.settings.get("reader_zoom_custom", False))
        self._zoom = (
            float(self.ctx.settings.get("reader_zoom", 1.0) or 1.0)
            if not self._fit_whole else 1.0
        )
        self.zoom_label.setText(f"{int(self._zoom * 100)}%")
        paged_zoom = 1.0 if self._fit_whole else self._zoom
        self.paged_view.set_zoom(paged_zoom, persist=False, emit=False)
        self.read_mode_control.blockSignals(True)
        self.read_mode_control.set_value(self._read_mode)
        self.read_mode_control.blockSignals(False)
        self._update_footer_hint()
        self.folder = folder
        self.paths = list(paths)
        self._start_index = max(0, min(len(paths) - 1, int(start_index)))
        self._photo_id = "local_" + hashlib.sha1(str(folder).lower().encode("utf-8")).hexdigest()[:18]
        self._options = UpscaleOptions.from_settings(self.ctx.settings)
        available = self.upscale.available(self._options)
        self._ai_enabled = bool(self.ctx.settings.get("ai_upscale", True)) and available
        self.ai_btn.blockSignals(True)
        self.ai_btn.setChecked(self._ai_enabled)
        self.ai_btn.setEnabled(available)
        self.ai_btn.blockSignals(False)
        self.model_combo.blockSignals(True)
        index = self.model_combo.findData(self._options.model)
        if index >= 0:
            self.model_combo.setCurrentIndex(index)
        self.model_combo.blockSignals(False)
        self.model_combo.setEnabled(available)
        self.title_label.setText(folder.name or str(folder))
        self.subtitle_label.setText(f"{len(paths)} 张图片  ·  {folder}")
        self._clear_pages()
        width = max(320, self.scroll.viewport().width())
        for index, path in enumerate(paths):
            page = StripPage(index, self.strip)
            page.set_view_width(width)
            page.set_path(str(path))
            self.strip_layout.insertWidget(self.strip_layout.count() - 1, page)
            self.pages.append(page)
        self.strip_layout.addStretch(1)
        self._apply_fit_zoom()
        self._sync_paged_paths(index=self._start_index, emit=False)
        self._show_active_view()
        self._update_progress_labels()
        self.status_label.setText("本地阅读")
        self.scroll.verticalScrollBar().setValue(0)
        QTimer.singleShot(0, self._reflow)
        QTimer.singleShot(80, self._jump_to_start)
        QTimer.singleShot(350, self._jump_to_start)
        self.setFocus(Qt.OtherFocusReason)

    def _clear_pages(self) -> None:
        for page in self.pages:
            page.setParent(None)
            page.deleteLater()
        self.pages = []
        _clear_layout(self.strip_layout)
        self.strip_layout.addStretch(1)
        self.paged_view.set_paths([], 0, emit=False)

    # -- reading mode: strip vs. single-page ----------------------------
    def _display_path_for_page(self, page: StripPage) -> str:
        if self._ai_enabled and page.enhanced_path:
            return page.enhanced_path
        return page.path or ""

    def _sync_paged_paths(self, index: int | None = None, *, emit: bool = True) -> None:
        paths = [self._display_path_for_page(page) for page in self.pages]
        if index is None:
            index = self.paged_view.current_index
        self.paged_view.set_paths(paths, index, emit=emit)

    def _show_active_view(self) -> None:
        target = self.paged_view if self._read_mode == "page" else self.scroll
        if self.stack.currentWidget() is not target:
            self.stack.setCurrentWidget(target)
            self.setFocus(Qt.OtherFocusReason)

    def _set_read_mode(self, mode: str) -> None:
        if mode not in ("strip", "page") or mode == self._read_mode:
            return
        position = self._position() if self.pages else (0, 0)
        self._read_mode = mode
        self.ctx.settings.set("reader_mode", mode)
        self.read_mode_control.blockSignals(True)
        self.read_mode_control.set_value(mode)
        self.read_mode_control.blockSignals(False)
        self._update_footer_hint()
        index = position[0] if mode == "strip" else self.paged_view.current_index
        self._sync_paged_paths(index=index, emit=False)
        self._show_active_view()
        self._update_progress_labels()
        if mode == "page":
            if self._fullscreen:
                self.paged_view.control_bar.hide()
            self._request_paged_upscale()
        else:
            self._reflow()
            QTimer.singleShot(30, lambda: self.restore_position(*position))
            self._ensure_visible()

    def _on_paged_changed(self, index: int, total: int) -> None:
        if self._read_mode != "page":
            return
        self._update_progress_labels()
        self._request_paged_upscale()

    def _request_paged_upscale(self) -> None:
        if self._read_mode != "page" or not self.pages:
            return
        current = self.paged_view.current_index
        for offset in (0, 1, -1, 2, -2):
            index = current + offset
            if 0 <= index < len(self.pages):
                page = self.pages[index]
                self._request_upscale(page, priority=True)
                page.ensure_loaded()

    def _update_progress_labels(self) -> None:
        if self._read_mode == "page":
            total = self.paged_view.total or len(self.paths)
            current = self.paged_view.current_index
            self.progress_label.setText(
                f"第 {current + 1} / {total} 页" if total else "第 0 / 0 页"
            )
        else:
            self.progress_label.setText(f"共 {len(self.paths)} 张图片")

    def _jump_to_start(self) -> None:
        if not self.pages:
            return
        page = self.pages[self._start_index]
        bar = self.scroll.verticalScrollBar()
        bar.setValue(max(0, min(bar.maximum(), page.y())))
        self._ensure_visible()

    def _position(self) -> tuple[int, int]:
        if not self.pages:
            return 0, 0
        top = self.scroll.verticalScrollBar().value()
        for page in self.pages:
            y = page.y()
            if y <= top < y + page.height():
                return page.index, max(0, top - y)
        return 0, 0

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
        if self._read_mode == "page":
            return
        self._apply_fit_zoom()
        position = self._position() if self.pages else None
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
        if position:
            QTimer.singleShot(0, lambda: self.restore_position(*position))
        else:
            QTimer.singleShot(0, self._jump_to_start)

    def restore_position(self, index: int, offset: int) -> None:
        if not self.pages:
            return
        index = max(0, min(len(self.pages) - 1, int(index)))
        page = self.pages[index]
        bar = self.scroll.verticalScrollBar()
        bar.setValue(max(0, min(bar.maximum(), page.y() + max(0, int(offset)))))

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
        self._zoom = value
        self.zoom_label.setText(f"{int(value * 100)}%")
        if persist:
            self._save_zoom(value)
        self._reflow()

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
        if not self._fullscreen:
            return
        self._fullscreen = False
        self._fullscreen_chrome.exit()
        self.fullscreen_btn.setText("全屏")

    def _on_scroll(self) -> None:
        QTimer.singleShot(0, self._ensure_visible)

    def eventFilter(self, obj, event) -> bool:
        if obj is self.scroll.viewport() and event.type() == QEvent.Wheel:
            if event.modifiers() & Qt.ControlModifier:
                self._on_zoom_wheel(event.angleDelta().y())
                event.accept()
                return True
        if obj is self.scroll.viewport() and event.type() in (QEvent.Resize, QEvent.Show):
            QTimer.singleShot(50, self._reflow)
        return super().eventFilter(obj, event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        QTimer.singleShot(50, self._reflow)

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

    def _request_upscale(self, page: StripPage, *, priority: bool = False) -> None:
        if not self._ai_enabled or not page.path or not self.upscale.available(self._options):
            return
        self.upscale.request(self._token, self._photo_id, page.index, page.path, self._options, priority=priority)

    def _toggle_ai(self, checked: bool) -> None:
        if checked and not self.upscale.available(self._options):
            self.ai_btn.blockSignals(True)
            self.ai_btn.setChecked(False)
            self.ai_btn.blockSignals(False)
            self.ctx.toast("当前模型不可用", "warning")
            return
        self._ai_enabled = checked
        self.ctx.settings.set("ai_upscale", checked)
        if not checked:
            self.upscale.cancel_token(self._token)
        for page in self.pages:
            page.set_use_enhanced(checked)
            if not checked:
                page.release()
        if self._read_mode == "page":
            self._sync_paged_paths()
            self._request_paged_upscale()
        else:
            self._ensure_visible()

    def _on_model_changed(self, index: int) -> None:
        key = str(self.model_combo.itemData(index) or "")
        if not key or not self.paths:
            return
        self.ctx.settings.set("ai_model", key)
        self._options = UpscaleOptions.from_settings(self.ctx.settings)
        self.ctx.settings.set("ai_scale", self._options.scale)
        self.upscale.cancel_token(self._token)
        self._token = uuid.uuid4().hex
        self._upscaled_count = 0
        self._upscaled_done.clear()
        for page in self.pages:
            page.clear_enhanced()
            page.set_use_enhanced(self._ai_enabled)
        if self._read_mode == "page":
            self._sync_paged_paths()
        available = self.upscale.available(self._options)
        self.ai_btn.setEnabled(available)
        if not available:
            self.ctx.toast(f"{self._options.spec.label} 模型不可用", "warning")
            return
        if self._ai_enabled:
            if self._read_mode == "page":
                self._request_paged_upscale()
            else:
                self._ensure_visible()

    def _on_upscaled(self, token: str, index: int, path: str) -> None:
        if token != self._token or not (0 <= index < len(self.pages)):
            return
        self.pages[index].set_enhanced(path)
        if self._ai_enabled and index not in self._upscaled_done:
            self._upscaled_done.add(index)
            self._upscaled_count = len(self._upscaled_done)
            self.status_label.setText(f"AI 超分 {self._upscaled_count}/{len(self.pages)} 张")
        if self._read_mode == "page":
            if self._ai_enabled:
                self.paged_view.set_path(index, path)
            self._request_paged_upscale()
        else:
            self._ensure_visible()

    def _on_upscale_failed(self, token: str, index: int, message: str) -> None:
        if token == self._token:
            self.status_label.setText(f"第 {index + 1} 张超分失败")

    def _on_upscale_unavailable(self, message: str) -> None:
        self._ai_enabled = False
        self.ai_btn.blockSignals(True)
        self.ai_btn.setChecked(False)
        self.ai_btn.setEnabled(False)
        self.ai_btn.blockSignals(False)
        for page in self.pages:
            page.set_use_enhanced(False)
        if self._read_mode == "page":
            self._sync_paged_paths()
        self.ctx.toast(message, "warning", 3500)

    def _open_folder(self) -> None:
        if self.folder:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.folder)))

    def stop(self) -> None:
        self._set_fullscreen(False)
        if self._token:
            self.upscale.cancel_token(self._token)
            self._token = ""
        self._clear_pages()
        self.paths = []


class LocalUpscaleWorker(QThread):
    progress = Signal(int, int, str)
    completed = Signal(int, int)
    failed = Signal(str)

    def __init__(self, jobs: list[tuple[Path, Path, UpscaleOptions]], parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.jobs = jobs
        self._cancel = False
        self._runner = SuperResolutionRunner()

    def cancel(self) -> None:
        self._cancel = True
        self._runner.shutdown()

    def run(self) -> None:
        done = 0
        failed = 0
        total = len(self.jobs)
        for index, (source, target, options) in enumerate(self.jobs, start=1):
            if self._cancel:
                break
            self.progress.emit(index - 1, total, f"正在处理：{source.name}")
            try:
                self._runner.run(source, target, options)
                done += 1
            except Exception as exc:
                failed += 1
                self.progress.emit(index, total, f"失败：{source.name} — {exc}")
        self.completed.emit(done, failed)


class ReadingPage(QWidget):
    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._root = Path(ctx.settings.download_dir)
        self._custom_folder = False
        self._images: list[Path] = []
        self._cards: dict[Path, LocalImageCard] = {}
        self._generation = 0
        self._upscale_sources: list[Path] = []
        self._upscale_worker: LocalUpscaleWorker | None = None
        self._build()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(28, 22, 28, 22)
        outer.setSpacing(14)
        self._outer_layout = outer
        self.header = PageHeader("阅读", "本地下载阅读、在线阅读历史与本地图片超分")
        outer.addWidget(self.header)

        self.view_stack = QStackedWidget()
        outer.addWidget(self.view_stack, 1)
        self.library = QWidget()
        lib = QVBoxLayout(self.library)
        lib.setContentsMargins(0, 0, 0, 0)
        lib.setSpacing(12)
        self.tabs = SegmentedControl(
            [("本地下载", "local"), ("在线阅读历史", "history"), ("图片超分", "upscale")]
        )
        self.tabs.changed.connect(self._switch_tab)
        lib.addWidget(self.tabs)
        self.tab_stack = QStackedWidget()
        lib.addWidget(self.tab_stack, 1)
        self.local_tab = self._build_local_tab()
        self.history_tab = self._build_history_tab()
        self.upscale_tab = self._build_upscale_tab()
        self.tab_stack.addWidget(self.local_tab)
        self.tab_stack.addWidget(self.history_tab)
        self.tab_stack.addWidget(self.upscale_tab)
        self.view_stack.addWidget(self.library)

        self.local_reader = LocalReaderPane(self.ctx, self)
        self.local_reader.back_requested.connect(self._close_local_reader)
        self.view_stack.addWidget(self.local_reader)
        self.view_stack.setCurrentWidget(self.library)

    # -- local tab ------------------------------------------------------
    def _build_local_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        row = QFrame()
        row.setProperty("card", "soft")
        rl = QHBoxLayout(row)
        rl.setContentsMargins(12, 9, 12, 9)
        rl.setSpacing(8)
        self.folder_edit = QLineEdit(str(self._root))
        self.folder_edit.setReadOnly(False)
        self.folder_edit.setPlaceholderText("选择包含图片的文件夹")
        self.folder_edit.returnPressed.connect(self._scan_from_edit)
        rl.addWidget(self.folder_edit, 1)
        choose = text_button("选择文件夹", "folder", cls="soft")
        choose.clicked.connect(self._choose_folder)
        rl.addWidget(choose)
        refresh = icon_button("refresh", "重新扫描", size=15, button_size=34)
        refresh.clicked.connect(self._scan_from_edit)
        rl.addWidget(refresh)
        open_btn = icon_button("external", "在文件管理器中打开", size=15, button_size=34)
        open_btn.clicked.connect(lambda: self._open_folder(Path(self.folder_edit.text())))
        rl.addWidget(open_btn)
        layout.addWidget(row)

        self.local_info = label("正在扫描图片…", "muted")
        layout.addWidget(self.local_info)
        self.local_scroll = QScrollArea()
        self.local_scroll.setWidgetResizable(True)
        self.local_scroll.setFrameShape(QFrame.NoFrame)
        self.local_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.local_container = QWidget()
        self.local_flow = FlowLayout(self.local_container, margin=0, h_spacing=12, v_spacing=12)
        self.local_scroll.setWidget(self.local_container)
        layout.addWidget(self.local_scroll, 1)
        self.local_empty = EmptyState(
            "这个文件夹里没有可阅读的图片",
            "支持 JPG、PNG、WebP、BMP、GIF；默认扫描下载目录及其子文件夹。",
            "image",
            "重新选择文件夹",
        )
        self.local_empty.action_clicked.connect(self._choose_folder)
        layout.addWidget(self.local_empty, 1)
        self.local_empty.hide()
        return page

    def _build_history_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        top = QHBoxLayout()
        self.history_hint = label(
            "记录点击“在线阅读”后打开的漫画与上次位置；登录后可同步账号观看历史",
            "muted",
        )
        top.addWidget(self.history_hint)
        top.addStretch(1)
        self.history_sync_btn = text_button("同步账号历史", "refresh", cls="soft")
        self.history_sync_btn.setToolTip("把 JM 账号的观看历史合并到本机历史")
        self.history_sync_btn.clicked.connect(self._sync_history)
        top.addWidget(self.history_sync_btn)
        clear_btn = text_button("清空历史", "minus", cls="ghost")
        clear_btn.clicked.connect(self._clear_history)
        top.addWidget(clear_btn)
        layout.addLayout(top)
        self.history_scroll = QScrollArea()
        self.history_scroll.setWidgetResizable(True)
        self.history_scroll.setFrameShape(QFrame.NoFrame)
        self.history_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.history_container = QWidget()
        self.history_layout = QVBoxLayout(self.history_container)
        self.history_layout.setContentsMargins(0, 0, 0, 0)
        self.history_layout.setSpacing(9)
        self.history_layout.addStretch(1)
        self.history_scroll.setWidget(self.history_container)
        layout.addWidget(self.history_scroll, 1)
        self.history_empty = EmptyState(
            "还没有在线阅读历史",
            "在作品详情页点击“在线阅读”或双击章节后，这里会记录上次阅读位置。",
            "clock",
        )
        self.history_empty.hide()
        layout.addWidget(self.history_empty, 1)
        return page

    def _build_upscale_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        intro = SectionHeader(
            "本地图片超分",
            "批量超分本地图片；模型、倍率、分块与 TTA 均可调整",
            icon_name="sparkles",
        )
        layout.addWidget(intro)

        files_card = QFrame()
        files_card.setProperty("card", "soft")
        fl = QVBoxLayout(files_card)
        fl.setContentsMargins(14, 12, 14, 12)
        fl.setSpacing(9)
        file_row = QHBoxLayout()
        self.upscale_files_label = label("未选择图片", "muted")
        file_row.addWidget(self.upscale_files_label, 1)
        choose_files = text_button("选择图片", "image", cls="soft")
        choose_files.clicked.connect(self._choose_upscale_files)
        file_row.addWidget(choose_files)
        choose_folder = text_button("选择文件夹", "folder", cls="soft")
        choose_folder.clicked.connect(self._choose_upscale_folder)
        file_row.addWidget(choose_folder)
        fl.addLayout(file_row)
        self.upscale_preview = label("", "dim")
        self.upscale_preview.setWordWrap(True)
        fl.addWidget(self.upscale_preview)
        layout.addWidget(files_card)

        params = QFrame()
        params.setProperty("card", "soft")
        pl = QVBoxLayout(params)
        pl.setContentsMargins(14, 12, 14, 12)
        pl.setSpacing(10)
        grid = QHBoxLayout()
        grid.setSpacing(12)
        grid.addWidget(label("模型", "dim"))
        self.up_model = QComboBox()
        for key in MODEL_ORDER:
            self.up_model.addItem(model_label(key), key)
        self.up_model.setMinimumWidth(230)
        self.up_model.currentIndexChanged.connect(self._sync_upscale_scales)
        grid.addWidget(self.up_model)
        grid.addSpacing(8)
        grid.addWidget(label("放大倍率", "dim"))
        self.up_scale = QComboBox()
        self.up_scale.setFixedWidth(82)
        grid.addWidget(self.up_scale)
        grid.addSpacing(8)
        grid.addWidget(label("分块", "dim"))
        self.up_tile = QComboBox()
        for text, value in (("自动", 0), ("128", 128), ("256", 256), ("512", 512), ("1024", 1024)):
            self.up_tile.addItem(text, value)
        self.up_tile.setFixedWidth(105)
        grid.addWidget(self.up_tile)
        self.up_tta = QCheckBox("TTA（更慢，质量更高）")
        grid.addWidget(self.up_tta)
        grid.addStretch(1)
        pl.addLayout(grid)
        mode_row = QHBoxLayout()
        mode_row.setSpacing(14)
        mode_row.addWidget(label("输出方式", "dim"))
        self.mode_group = QButtonGroup(self)
        self.replace_radio = QRadioButton("替换原图")
        self.copy_radio = QRadioButton("另存为副本")
        self.copy_radio.setChecked(True)
        self.mode_group.addButton(self.replace_radio)
        self.mode_group.addButton(self.copy_radio)
        self.replace_radio.toggled.connect(self._sync_output_mode)
        mode_row.addWidget(self.replace_radio)
        mode_row.addWidget(self.copy_radio)
        mode_row.addSpacing(12)
        mode_row.addWidget(label("副本目录", "dim"))
        self.out_dir_edit = QLineEdit(str(self._root))
        mode_row.addWidget(self.out_dir_edit, 1)
        out_btn = icon_button("folder", "选择副本目录", size=15, button_size=32)
        out_btn.clicked.connect(self._choose_out_dir)
        mode_row.addWidget(out_btn)
        pl.addLayout(mode_row)
        layout.addWidget(params)

        run_row = QHBoxLayout()
        self.up_run = text_button("开始超分", "sparkles", cls="primary")
        self.up_run.clicked.connect(self._start_local_upscale)
        run_row.addWidget(self.up_run)
        self.up_cancel = text_button("取消", "close", cls="ghost")
        self.up_cancel.clicked.connect(self._cancel_local_upscale)
        self.up_cancel.setEnabled(False)
        run_row.addWidget(self.up_cancel)
        self.up_open_out = text_button("打开输出目录", "folder", cls="ghost")
        self.up_open_out.clicked.connect(self._open_out_dir)
        self.up_open_out.setEnabled(False)
        run_row.addWidget(self.up_open_out)
        run_row.addStretch(1)
        layout.addLayout(run_row)
        self.up_progress = QProgressBar()
        self.up_progress.setRange(0, 100)
        self.up_progress.setValue(0)
        self.up_progress.setTextVisible(True)
        layout.addWidget(self.up_progress)
        self.up_status = label("", "muted")
        self.up_status.setWordWrap(True)
        layout.addWidget(self.up_status)
        self.up_log = label("", "dim")
        self.up_log.setWordWrap(True)
        layout.addWidget(self.up_log)
        layout.addStretch(1)
        self._sync_upscale_scales()
        return page

    # -- navigation -----------------------------------------------------
    def on_show(self) -> None:
        self.refresh_history()
        self._maybe_sync_history()
        default = Path(self.ctx.settings.download_dir)
        if not self._custom_folder and default != self._root:
            self._root = default
            self.folder_edit.setText(str(default))
            self._images = []
        if not self._images:
            self.scan_local(Path(self.folder_edit.text() or self._root))

    def _switch_tab(self, key: str) -> None:
        index = {"local": 0, "history": 1, "upscale": 2}.get(key, 0)
        self.tab_stack.setCurrentIndex(index)
        if key == "history":
            self.refresh_history()
            self._maybe_sync_history()

    def _sync_history(self) -> None:
        if not self.ctx.service.is_logged_in:
            self.ctx.toast("请先登录 JM 账号后再同步观看历史", "warning")
            self.ctx.login(False)
            if self.ctx.service.is_logged_in:
                self.ctx.window.sync_history(manual=True)
            return
        self.ctx.window.sync_history(manual=True)

    def _maybe_sync_history(self) -> None:
        if not self.ctx.service.is_logged_in:
            return
        if not bool(self.ctx.settings.get("jm_history_auto_sync", True)):
            return
        self.ctx.window.sync_history(manual=False)

    def _choose_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择图片文件夹", self.folder_edit.text() or str(self._root))
        if folder:
            self._custom_folder = True
            self.folder_edit.setText(folder)
            self.scan_local(Path(folder))

    def _scan_from_edit(self) -> None:
        self._custom_folder = True
        self.scan_local(Path(self.folder_edit.text().strip() or str(self._root)))

    def _open_folder(self, path: Path) -> None:
        try:
            path.mkdir(parents=True, exist_ok=True)
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
        except Exception as exc:
            self.ctx.toast(f"无法打开文件夹：{exc}", "error")

    # -- local scan -----------------------------------------------------
    def scan_local(self, folder: Path) -> None:
        if not folder.exists() or not folder.is_dir():
            self.ctx.toast("文件夹不存在", "warning")
            return
        self._root = folder
        self.folder_edit.setText(str(folder))
        self._generation += 1
        generation = self._generation
        self._clear_cards()
        self.local_empty.hide()
        self.local_scroll.show()
        self.local_info.setText("正在扫描图片…")
        self._images = _scan_images(folder)
        if not self._images:
            self.local_info.setText(f"没有找到图片：{folder}")
            self.local_scroll.hide()
            self.local_empty.show()
            return
        self.local_info.setText(f"找到 {len(self._images)} 张图片（最多显示 {MAX_LOCAL_IMAGES} 张）")
        self.local_scroll.show()
        self.local_empty.hide()
        for path in self._images:
            card = LocalImageCard(path, self.local_container)
            card.selected.connect(self._open_local)
            self.local_flow.addWidget(card)
            self._cards[path] = card
            run_async(
                _read_thumbnail,
                path,
                QSize(300, 400),
                on_result=lambda image, p=path, g=generation: self._set_thumb(g, p, image),
            )

    def _set_thumb(self, generation: int, path: Path, image: QImage) -> None:
        if generation != self._generation:
            return
        card = self._cards.get(path)
        if card is not None and image is not None and not image.isNull():
            card.set_thumbnail(image)

    def _clear_cards(self) -> None:
        self._cards.clear()
        _clear_layout(self.local_flow)

    def _open_local(self, path: Path) -> None:
        folder = path.parent
        paths = sorted([p for p in self._images if p.parent == folder], key=_natural_key)
        if not paths:
            return
        try:
            index = paths.index(path)
        except ValueError:
            index = 0
        self.local_reader.open(folder, paths, index)
        self.header.hide()
        self._outer_layout.setContentsMargins(0, 0, 0, 0)
        self.view_stack.setCurrentWidget(self.local_reader)

    def _close_local_reader(self) -> None:
        self.local_reader.stop()
        self.header.show()
        self._outer_layout.setContentsMargins(28, 22, 28, 22)
        self.view_stack.setCurrentWidget(self.library)

    def handle_escape(self) -> bool:
        if self.view_stack.currentWidget() is self.local_reader:
            if self.local_reader.is_fullscreen():
                self.local_reader._set_fullscreen(False)
                return True
            self._close_local_reader()
            return True
        return False

    def on_fullscreen_cancelled(self) -> None:
        self.local_reader.on_fullscreen_cancelled()

    # -- history --------------------------------------------------------
    def refresh_history(self) -> None:
        _clear_layout(self.history_layout)
        entries = self.ctx.history.list()
        if not entries:
            self.history_scroll.hide()
            self.history_empty.show()
            self.history_layout.addStretch(1)
            return
        self.history_empty.hide()
        self.history_scroll.show()
        for entry in entries:
            card = HistoryCard(entry, self.history_container)
            card.selected.connect(self.ctx.window.open_reading_history)
            self.history_layout.addWidget(card)
        self.history_layout.addStretch(1)

    def _clear_history(self) -> None:
        from ..widgets.dialogs import ConfirmDialog

        if ConfirmDialog.ask(self, "清空阅读历史", "确定清空所有在线阅读历史吗？", "清空", danger=True):
            self.ctx.history.clear()
            self.refresh_history()

    # -- local upscale --------------------------------------------------
    def _choose_upscale_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "选择要超分的图片",
            str(self._root),
            "图片 (*.jpg *.jpeg *.png *.webp *.bmp *.gif)",
        )
        if files:
            self._set_upscale_sources([Path(f) for f in files])

    def _choose_upscale_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择图片文件夹", str(self._root))
        if folder:
            self._set_upscale_sources(_scan_images(Path(folder), 1000))

    def _set_upscale_sources(self, paths: list[Path]) -> None:
        self._upscale_sources = [p for p in paths if p.suffix.lower() in IMAGE_EXTS]
        self.upscale_files_label.setText(f"已选择 {len(self._upscale_sources)} 张图片")
        preview = "\n".join(str(p) for p in self._upscale_sources[:5])
        if len(self._upscale_sources) > 5:
            preview += f"\n… 另有 {len(self._upscale_sources) - 5} 张"
        self.upscale_preview.setText(preview)
        if self._upscale_sources:
            self.out_dir_edit.setText(str(self._upscale_sources[0].parent))

    def _sync_upscale_scales(self, *_args) -> None:
        key = str(self.up_model.currentData() or "")
        spec = MODEL_SPECS.get(key)
        current = self.up_scale.currentData()
        self.up_scale.blockSignals(True)
        self.up_scale.clear()
        for value in (spec.scales if spec else (2, 3, 4)):
            self.up_scale.addItem(f"{value}×", value)
        index = self.up_scale.findData(current)
        self.up_scale.setCurrentIndex(max(0, index))
        self.up_scale.blockSignals(False)

    def _sync_output_mode(self, *_args) -> None:
        copy = self.copy_radio.isChecked()
        self.out_dir_edit.setEnabled(copy)

    def _choose_out_dir(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择副本输出目录", self.out_dir_edit.text())
        if folder:
            self.out_dir_edit.setText(folder)

    def _open_out_dir(self) -> None:
        path = Path(self.out_dir_edit.text())
        self._open_folder(path)

    def _start_local_upscale(self) -> None:
        if self._upscale_worker is not None and self._upscale_worker.isRunning():
            return
        if not self._upscale_sources:
            self.ctx.toast("请先选择要超分的图片", "warning")
            return
        key = str(self.up_model.currentData() or "")
        specs = MODEL_SPECS.get(key)
        if specs is None:
            return
        if not UpscaleService.instance().runner.available(key):
            self.ctx.toast(f"{model_label(key)} 模型不可用", "warning")
            return
        replace = self.replace_radio.isChecked()
        if replace:
            from ..widgets.dialogs import ConfirmDialog

            if not ConfirmDialog.ask(
                self,
                "替换原图",
                f"将用超分结果覆盖 {len(self._upscale_sources)} 张原图。此操作不可撤销，是否继续？",
                "开始替换",
                danger=True,
            ):
                return
        out_dir = Path(self.out_dir_edit.text().strip() or str(self._upscale_sources[0].parent))
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            self.ctx.toast(f"无法创建输出目录：{exc}", "error")
            return
        scale = int(self.up_scale.currentData() or 2)
        tile = int(self.up_tile.currentData() or 0)
        tta = self.up_tta.isChecked()
        jobs: list[tuple[Path, Path, UpscaleOptions]] = []
        skipped = 0
        for source in self._upscale_sources:
            fmt = UPSCALE_EXTS.get(source.suffix.lower())
            if fmt is None:
                skipped += 1
                continue
            if replace:
                target = source
            else:
                target = out_dir / f"{source.stem}_upscaled{source.suffix}"
            options = UpscaleOptions(
                model=key, scale=scale, tile=tile, tta=tta, output_format=fmt
            )
            jobs.append((source, target, options))
        if not jobs:
            self.ctx.toast("没有可处理的图片格式", "warning")
            return
        if skipped:
            self.ctx.toast(f"已跳过 {skipped} 张不支持替换的图片", "info")
        self.up_progress.setValue(0)
        self.up_status.setText("准备开始…")
        self.up_log.setText("")
        self.up_run.setEnabled(False)
        self.up_cancel.setEnabled(True)
        self._set_upscale_controls_enabled(False)
        worker = LocalUpscaleWorker(jobs, self)
        worker.progress.connect(self._on_upscale_progress)
        worker.completed.connect(self._on_upscale_completed)
        worker.finished.connect(lambda: self._finish_upscale_worker(worker))
        self._upscale_worker = worker
        worker.start()

    def _set_upscale_controls_enabled(self, enabled: bool) -> None:
        for widget in (
            self.up_model,
            self.up_scale,
            self.up_tile,
            self.up_tta,
            self.replace_radio,
            self.copy_radio,
            self.out_dir_edit,
        ):
            widget.setEnabled(enabled)

    def _on_upscale_progress(self, done: int, total: int, message: str) -> None:
        self.up_progress.setMaximum(max(1, total))
        self.up_progress.setValue(done)
        self.up_status.setText(message)
        self.up_log.setText(message)

    def _on_upscale_completed(self, done: int, failed: int, message: str = "") -> None:
        self.up_progress.setValue(self.up_progress.maximum())
        self.up_run.setEnabled(True)
        self.up_cancel.setEnabled(False)
        self.up_open_out.setEnabled(True)
        self._set_upscale_controls_enabled(True)
        text = f"完成：成功 {done} 张，失败 {failed} 张"
        if message:
            text += f"\n{message}"
        self.up_status.setText(text)
        self.ctx.toast(f"图片超分完成：成功 {done} 张，失败 {failed} 张", "success" if failed == 0 else "warning", 3500)

    def _finish_upscale_worker(self, worker) -> None:
        if self._upscale_worker is worker:
            self._upscale_worker = None
        worker.deleteLater()

    def _cancel_local_upscale(self) -> None:
        if self._upscale_worker is not None:
            self._upscale_worker.cancel()
            self.up_status.setText("正在取消…")

    def shutdown(self) -> None:
        self.local_reader.stop()
        if self._upscale_worker is not None and self._upscale_worker.isRunning():
            self._upscale_worker.cancel()
            self._upscale_worker.wait(2500)
