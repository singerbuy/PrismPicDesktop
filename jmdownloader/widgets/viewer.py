"""Full-size gallery viewer with an opt-in super-resolution switch."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import replace
from pathlib import Path
import hashlib
import logging
import time

from PySide6.QtCore import (
    QBuffer,
    QEvent,
    QIODevice,
    QRectF,
    QSize,
    QSizeF,
    Qt,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QCursor,
    QDesktopServices,
    QGuiApplication,
    QIcon,
    QImage,
    QImageReader,
    QKeySequence,
    QPainter,
    QPixmap,
    QShortcut,
)
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QGraphicsPixmapItem,
    QGraphicsScene,
    QGraphicsView,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSlider,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

try:
    from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
    from PySide6.QtMultimediaWidgets import QGraphicsVideoItem

    MULTIMEDIA_AVAILABLE = True
except Exception:
    QAudioOutput = None  # type: ignore[assignment]
    QMediaPlayer = None  # type: ignore[assignment]
    QGraphicsVideoItem = None  # type: ignore[assignment]
    MULTIMEDIA_AVAILABLE = False

from ..config import GALLERY_TMP_DIR, GALLERY_UPSCALE_DIR
from ..context import AppContext
from ..gallery.downloads import format_size
from ..gallery.hls_proxy import HlsProxy
from ..gallery.models import GalleryImage, GalleryPost
from ..theme import ACCENT, apply_dark_titlebar, icon
from ..upscale import MODEL_SPECS, UpscaleOptions, UpscaleService
from ..workers import run_async
from .base import Spinner, icon_button, label, text_button
from .fullscreen import FullscreenChrome
from .layout import FlowLayout

RATING_TEXT = {"s": "安全", "q": "敏感", "e": "限制", "": "未知"}
VIDEO_EXTENSIONS = {"mp4", "webm", "mov", "m4v"}
log = logging.getLogger(__name__)


def _is_video_ext(ext: str) -> bool:
    return (ext or "").lower().lstrip(".") in VIDEO_EXTENSIONS


def _read_image(path: str, max_edge: int = 4096) -> QImage:
    reader = QImageReader(path)
    reader.setAutoTransform(True)
    size = reader.size()
    if size.isValid() and max(size.width(), size.height()) > max_edge:
        target = size.scaled(max_edge, max_edge, Qt.KeepAspectRatio)
        reader.setScaledSize(target)
    return reader.read()


def _decode_image(data: bytes, max_edge: int = 0) -> QImage:
    """Decode original bytes without down-scaling the source image.

    ``max_edge=0`` means full resolution.  A positive value is only useful for
    callers that explicitly want a bounded preview; the normal viewer path must
    keep every source pixel so High-DPI zooming stays sharp.
    """
    buffer = QBuffer()
    buffer.setData(data)
    if not buffer.open(QIODevice.ReadOnly):
        return QImage()
    reader = QImageReader(buffer)
    reader.setAutoTransform(True)
    size = reader.size()
    if (
        max_edge > 0
        and size.isValid()
        and max(size.width(), size.height()) > max_edge
    ):
        reader.setScaledSize(size.scaled(max_edge, max_edge, Qt.KeepAspectRatio))
    image = reader.read()
    buffer.close()
    if not image.isNull():
        return image
    # Qt does not ship an AVIF decoder in all builds; Pillow does.
    try:
        from io import BytesIO

        from PIL import Image

        with Image.open(BytesIO(data)) as source:
            rgba = source.convert("RGBA")
            width, height = rgba.size
            converted = QImage(
                rgba.tobytes("raw", "RGBA"),
                width,
                height,
                QImage.Format.Format_RGBA8888,
            ).copy()
            if max_edge > 0 and max(width, height) > max_edge:
                converted = converted.scaled(
                    max_edge,
                    max_edge,
                    Qt.KeepAspectRatio,
                    Qt.SmoothTransformation,
                )
            return converted
    except Exception:
        return QImage()


class SeekSlider(QSlider):
    """Horizontal slider that seeks immediately on click and while dragging."""

    seek_requested = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(Qt.Orientation.Horizontal, parent)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.dragging = False

    def _value_at(self, x: float) -> int:
        span = max(0, self.maximum() - self.minimum())
        handle = 13.0
        usable = max(1.0, self.width() - handle)
        ratio = max(0.0, min(1.0, (x - handle / 2.0) / usable))
        return self.minimum() + int(round(span * ratio))

    def _seek_from_event(self, event) -> None:
        value = self._value_at(event.position().x())
        self.setValue(value)
        self.seek_requested.emit(value)

    def mousePressEvent(self, event) -> None:
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self.isEnabled()
            and self.maximum() > self.minimum()
        ):
            self.dragging = True
            self._seek_from_event(event)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self.dragging:
            self._seek_from_event(event)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self.dragging and event.button() == Qt.MouseButton.LeftButton:
            self.dragging = False
            self._seek_from_event(event)
            event.accept()
            return
        super().mouseReleaseEvent(event)


class ZoomCanvas(QGraphicsView):
    fullscreen_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self._item = QGraphicsPixmapItem()
        self._item.setTransformationMode(Qt.SmoothTransformation)
        self._scene.addItem(self._item)
        self.setRenderHints(
            QPainter.RenderHint.Antialiasing
            | QPainter.RenderHint.SmoothPixmapTransform
            | QPainter.RenderHint.TextAntialiasing
        )
        self.setBackgroundBrush(Qt.black)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(
            QGraphicsView.ViewportAnchor.AnchorUnderMouse
        )
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setAlignment(Qt.AlignCenter)
        self.setToolTip("")
        self.viewport().setToolTip("")
        self.setMouseTracking(False)
        self.setAttribute(Qt.WA_Hover, False)
        self._fit_mode = True
        self._pixmap: QPixmap | None = None

    def set_image(self, pixmap: QPixmap) -> None:
        self._pixmap = pixmap
        self._item.setPixmap(pixmap)
        self._scene.setSceneRect(QRectF(pixmap.rect()))
        self._fit_mode = True
        self.fit()

    def clear_image(self) -> None:
        self._pixmap = None
        self._item.setPixmap(QPixmap())
        self._scene.setSceneRect(QRectF())

    def fit(self) -> None:
        if self._pixmap is None or self._pixmap.isNull():
            return
        self.resetTransform()
        self.fitInView(self._item, Qt.KeepAspectRatio)
        self._fit_mode = True

    def actual_size(self) -> None:
        if self._pixmap is None or self._pixmap.isNull():
            return
        self.resetTransform()
        # Map one source pixel to one physical screen pixel on High-DPI
        # displays (view coordinates are device-independent).
        ratio = max(1.0, self.devicePixelRatioF())
        if ratio > 1.0:
            self.scale(1.0 / ratio, 1.0 / ratio)
        self._fit_mode = False

    def zoom_by(self, factor: float) -> None:
        if self._pixmap is None or self._pixmap.isNull():
            return
        current = self.transform().m11()
        target = current * factor
        if target < 0.05 or target > 12.0:
            return
        self.scale(factor, factor)
        self._fit_mode = False

    def wheelEvent(self, event) -> None:
        if self._pixmap is None or self._pixmap.isNull():
            return
        delta = event.angleDelta().y()
        if delta:
            self.zoom_by(1.16 if delta > 0 else 1 / 1.16)
            event.accept()
            return
        super().wheelEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self.fullscreen_requested.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._fit_mode:
            self.fit()


class GalleryViewerDialog(QDialog):
    tag_search_requested = Signal(str)

    def __init__(
        self,
        ctx: AppContext,
        site_name: str,
        posts: list[GalleryPost],
        index: int,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._site_name = site_name
        self._posts = list(posts)
        self._index = max(0, min(index, max(0, len(self._posts) - 1)))
        self._image_index = 0
        self._album_mode = False
        self._album_key = ""
        self._album_buttons: list[QPushButton] = []
        self._strip_hover = False
        self._video_seq = 0
        self._video_temp_path: Path | None = None
        self._hls_proxy: HlsProxy | None = None
        self._pending_seek = None
        self._pending_seek_deadline = 0.0
        self._seek_retry_active = False
        self._video_controls_hover = False
        self._cache: "OrderedDict[str, tuple[QImage, bytes, bool]]" = OrderedDict()
        self._details: dict[str, GalleryPost] = {}
        self._original: QPixmap | None = None
        self._sr_pixmap: QPixmap | None = None
        self._source_bytes: bytes = b""
        self._source_ext = "jpg"
        self._source_is_sample = False
        self._verify_sites: set[str] = set()
        self._sr_retries = 0
        self._sr_post: GalleryPost | None = None
        self._sr_request_id = ""
        self._token = 0
        self._upscale = UpscaleService.instance()
        self._upscale.file_ready.connect(self._on_sr_ready)
        self._upscale.file_failed.connect(self._on_sr_failed)
        self._fullscreen = False
        self._geometry_before_fs = None
        self._window_state_before_fs = None
        self._fullscreen_chrome: FullscreenChrome | None = None
        try:
            from ..gallery.tags_cn import connect_tag_refresh

            connect_tag_refresh(self, self._on_tags_ready)
        except Exception:
            pass
        self.setWindowTitle("图库查看器")
        self.setModal(True)
        self.resize(1320, 880)
        self.setMinimumSize(980, 680)
        self._build()
        self._player = None
        self._audio = None
        if MULTIMEDIA_AVAILABLE and self.video_widget is not None:
            try:
                self._audio = QAudioOutput(self)
                self._player = QMediaPlayer(self)
                self._player.setAudioOutput(self._audio)
                self._player.setVideoOutput(self.video_item)
                self._player.playbackStateChanged.connect(
                    self._sync_video_button
                )
                self._player.positionChanged.connect(self._on_video_position)
                self._player.durationChanged.connect(self._on_video_duration)
                self._player.errorOccurred.connect(self._on_video_error)
            except Exception:
                log.warning("QtMultimedia 初始化失败", exc_info=True)
                self._player = None
                self._audio = None
        self._restore_volume()
        self._overlay_hide_timer = QTimer(self)
        self._overlay_hide_timer.setSingleShot(True)
        self._overlay_hide_timer.timeout.connect(self._hide_floating_overlays)
        self._fullscreen_chrome = FullscreenChrome(
            self.topbar, self.hint, self.sidebar, self.sidebar_toggle
        )
        self.setMouseTracking(True)
        self.canvas.viewport().setMouseTracking(True)
        for obj in (
            self,
            self.canvas_box,
            self.canvas.viewport(),
            self.video_widget,
            self.video_widget.viewport() if self.video_widget is not None else None,
            self.video_controls,
            self.video_play_btn,
            self.video_time,
            self.video_slider,
            self.mute_btn,
            self.volume_slider,
            self.video_fullscreen_btn,
            self.album_strip,
            self.album_position,
            self.album_scroll.viewport(),
            self.album_scroll.horizontalScrollBar(),
            self.album_inner,
        ):
            if obj is None:
                continue
            try:
                obj.installEventFilter(self)
            except Exception:
                pass
        self._install_shortcuts()
        if self._posts:
            self._load(self._index)

    # ------------------------------------------------------------------
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        bar = QFrame()
        self.topbar = bar
        bar.setStyleSheet(
            "QFrame { background: #FFFDFB; border-bottom: 1px solid #F5EBE4; }"
        )
        bar.setFixedHeight(58)
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(14, 8, 14, 8)
        bl.setSpacing(8)

        self.prev_btn = icon_button("back", "上一张（←）", size=15, button_size=32)
        self.prev_btn.clicked.connect(lambda: self._step(-1))
        self.next_btn = icon_button(
            "chevron_right", "下一张（→）", size=15, button_size=32
        )
        self.next_btn.clicked.connect(lambda: self._step(1))
        self.position_label = label("0 / 0", "muted")
        self.position_label.setMinimumWidth(72)
        self.position_label.setAlignment(Qt.AlignCenter)
        bl.addWidget(self.prev_btn)
        bl.addWidget(self.position_label)
        bl.addWidget(self.next_btn)
        bl.addSpacing(10)

        self.zoom_out_btn = icon_button("minus", "缩小（-）", size=14, button_size=30)
        self.zoom_out_btn.clicked.connect(lambda: self.canvas.zoom_by(1 / 1.2))
        self.zoom_in_btn = icon_button("plus", "放大（+）", size=14, button_size=30)
        self.zoom_in_btn.clicked.connect(lambda: self.canvas.zoom_by(1.2))
        self.fit_btn = text_button("适应", cls="ghost")
        self.fit_btn.setToolTip("适应窗口（F / 0）")
        self.fit_btn.clicked.connect(lambda: self.canvas.fit())
        bl.addWidget(self.zoom_out_btn)
        bl.addWidget(self.zoom_in_btn)
        bl.addWidget(self.fit_btn)
        self.play_btn = icon_button(
            "play", "播放 / 暂停视频（Space）", size=15, button_size=32
        )
        self.play_btn.clicked.connect(self._toggle_video_play)
        self.play_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.play_btn.hide()
        bl.addWidget(self.play_btn)
        self.fullscreen_btn = icon_button(
            "maximize", "全屏（F11 / 双击图片）", size=15, button_size=32
        )
        self.fullscreen_btn.clicked.connect(self._toggle_fullscreen)
        bl.addWidget(self.fullscreen_btn)
        bl.addStretch(1)

        self.spinner = Spinner(17)
        self.spinner.hide()
        bl.addWidget(self.spinner)
        self.status_label = label("", "muted")
        bl.addWidget(self.status_label)
        bl.addSpacing(6)

        self.sr_btn = QPushButton("超分")
        self.sr_btn.setCheckable(True)
        self.sr_btn.setIcon(icon("sparkles", "#CC7435", 15))
        self.sr_btn.setCursor(Qt.PointingHandCursor)
        self.sr_btn.setToolTip("开启后调用本地超分管道处理当前原图（默认关闭）")
        self.sr_btn.setEnabled(False)
        self.sr_btn.setStyleSheet(
            "QPushButton { background: #FFF3EA;"
            " border: 1px solid #F5D9C2; color: #CC7435;"
            " border-radius: 9px; padding: 7px 13px; }"
            "QPushButton:hover { background: #FFE7D3; }"
            "QPushButton:checked { background: #E8843C;"
            " border-color: #CC7435; color: #FFFFFF; }"
            "QPushButton:disabled { color: #A28571; background: #FDF5EF;"
            " border-color: #F5EBE4; }"
        )
        self.sr_btn.toggled.connect(self._on_sr_toggled)
        bl.addWidget(self.sr_btn)

        self.open_btn = icon_button("external", "打开原站", size=15, button_size=32)
        self.open_btn.clicked.connect(self._open_site)
        self.verify_btn = icon_button("shield", "打开站点验证", size=15, button_size=32)
        self.verify_btn.clicked.connect(self._verify_site)
        self.copy_btn = icon_button("copy", "复制原图链接", size=15, button_size=32)
        self.copy_btn.clicked.connect(self._copy_link)
        self.close_btn = icon_button("close", "关闭（Esc）", size=15, button_size=32)
        self.close_btn.clicked.connect(self.reject)
        bl.addWidget(self.open_btn)
        bl.addWidget(self.verify_btn)
        bl.addWidget(self.copy_btn)
        bl.addWidget(self.close_btn)
        root.addWidget(bar)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        canvas_box = QWidget()
        self.canvas_box = canvas_box
        canvas_layout = QVBoxLayout(canvas_box)
        canvas_layout.setContentsMargins(0, 0, 0, 0)
        canvas_layout.setSpacing(0)
        self.canvas = ZoomCanvas()
        self.canvas.setStyleSheet("QGraphicsView { background: #080A10; border: none; }")
        self.canvas.fullscreen_requested.connect(self._toggle_fullscreen)
        self.media_stack = QStackedWidget()
        self.media_stack.addWidget(self.canvas)
        self.video_widget = None
        self.video_item = None
        if MULTIMEDIA_AVAILABLE:
            # QGraphicsVideoItem renders into a normal QWidget viewport instead
            # of a native HWND, so floating overlays stay visible above video.
            video_view = QGraphicsView()
            video_scene = QGraphicsScene(video_view)
            self.video_item = QGraphicsVideoItem()
            self.video_item.setAspectRatioMode(Qt.AspectRatioMode.KeepAspectRatio)
            video_scene.addItem(self.video_item)
            video_view.setScene(video_scene)
            video_view.setFrameShape(QFrame.Shape.NoFrame)
            video_view.setBackgroundBrush(Qt.black)
            video_view.setAlignment(Qt.AlignCenter)
            video_view.setRenderHints(
                QPainter.RenderHint.Antialiasing
                | QPainter.RenderHint.SmoothPixmapTransform
            )
            video_view.setMouseTracking(True)
            video_view.viewport().setMouseTracking(True)
            video_view.setStyleSheet("QGraphicsView { background: #000; border: none; }")
            self.video_widget = video_view
            self.media_stack.addWidget(video_view)
        canvas_layout.addWidget(self.media_stack, 1)

        # Floating overlays are parented to canvas_box (not added to its
        # layout) so showing/hiding them never changes the media viewport size.
        self.video_controls = QFrame(canvas_box)
        self.video_controls.setObjectName("VideoControls")
        self.video_controls.setFixedHeight(46)
        self.video_controls.setStyleSheet(
            "QFrame#VideoControls { background: rgba(255,253,251,248);"
            " border: 1px solid #F0E2D8; border-radius: 11px; }"
            "QSlider::groove:horizontal { height: 4px; background: #F5EBE4;"
            " border-radius: 2px; }"
            "QSlider::sub-page:horizontal { background: #E8843C;"
            " border-radius: 2px; }"
            "QSlider::handle:horizontal { width: 13px; height: 13px;"
            " margin: -5px 0; border-radius: 6px; background: #E8843C; }"
        )
        video_layout = QHBoxLayout(self.video_controls)
        video_layout.setContentsMargins(12, 5, 12, 5)
        video_layout.setSpacing(10)
        self.video_play_btn = icon_button(
            "play", "播放 / 暂停（Space）", size=14, button_size=30
        )
        self.video_play_btn.clicked.connect(self._toggle_video_play)
        video_layout.addWidget(self.video_play_btn)
        self.video_time = label("00:00 / 00:00", "dim")
        self.video_time.setMinimumWidth(112)
        video_layout.addWidget(self.video_time)
        self.video_slider = SeekSlider()
        self.video_slider.setRange(0, 0)
        self.video_slider.setSingleStep(1000)
        self.video_slider.setPageStep(10000)
        self.video_slider.seek_requested.connect(self._seek_video)
        video_layout.addWidget(self.video_slider, 1)
        self.mute_btn = icon_button(
            "volume", "静音 / 取消静音", size=14, button_size=28, cls="ghost"
        )
        self.mute_btn.clicked.connect(self._toggle_mute)
        video_layout.addWidget(self.mute_btn)
        self.volume_slider = QSlider(Qt.Orientation.Horizontal)
        self.volume_slider.setObjectName("VolumeSlider")
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setFixedWidth(84)
        self.volume_slider.setToolTip("音量（滚轮调节）")
        self.volume_slider.valueChanged.connect(self._on_volume_changed)
        self.volume_slider.sliderReleased.connect(self._save_volume)
        video_layout.addWidget(self.volume_slider)
        self.video_fullscreen_btn = icon_button(
            "maximize", "全屏播放（F11）", size=14, button_size=30
        )
        self.video_fullscreen_btn.clicked.connect(self._toggle_fullscreen)
        video_layout.addWidget(self.video_fullscreen_btn)
        self.video_controls.hide()

        self.album_strip = QFrame(canvas_box)
        self.album_strip.setObjectName("AlbumStrip")
        self.album_strip.setFixedHeight(96)
        self.album_strip.setStyleSheet(
            "QFrame#AlbumStrip { background: rgba(255,253,251,246);"
            " border: 1px solid #F0E2D8; border-radius: 11px; }"
        )
        strip_layout = QHBoxLayout(self.album_strip)
        strip_layout.setContentsMargins(12, 6, 12, 6)
        strip_layout.setSpacing(10)
        self.album_position = label("", "dim")
        self.album_position.setFixedWidth(82)
        strip_layout.addWidget(self.album_position)
        self.album_scroll = QScrollArea()
        self.album_scroll.setWidgetResizable(False)
        self.album_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.album_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.album_scroll.setStyleSheet(
            "QScrollArea { background: transparent; border: none; }"
        )
        self.album_inner = QWidget()
        self.album_layout = QHBoxLayout(self.album_inner)
        self.album_layout.setContentsMargins(0, 0, 0, 0)
        self.album_layout.setSpacing(6)
        self.album_scroll.setWidget(self.album_inner)
        strip_layout.addWidget(self.album_scroll, 1)
        self.album_strip.hide()

        self.hint = label(
            "← / → 切换   滚轮或 +/- 缩放   0 适应   1 原始像素   F11 / 双击全屏   S 超分   Esc 关闭",
            "dim",
        )
        self.hint.setAlignment(Qt.AlignCenter)
        self.hint.setFixedHeight(24)
        self.hint.setStyleSheet("background: #FFFDFB; color: #A28571; font-size: 11px;")
        canvas_layout.addWidget(self.hint)
        body.addWidget(canvas_box, 1)

        # Slim side handle that collapses/expands the right detail panel; the
        # image canvas takes over the freed width automatically.
        self.sidebar_toggle = QPushButton()
        self.sidebar_toggle.setObjectName("ViewerSidebarToggle")
        self.sidebar_toggle.setFixedWidth(22)
        self.sidebar_toggle.setCursor(Qt.PointingHandCursor)
        self.sidebar_toggle.setIcon(icon("chevron_right", "#8C6B5A", 14))
        self.sidebar_toggle.setIconSize(QSize(14, 14))
        self.sidebar_toggle.setToolTip("隐藏右侧详情")
        self.sidebar_toggle.setStyleSheet(
            "QPushButton { background: #FFFDFB; border: none;"
            " border-left: 1px solid #F5EBE4; }"
            "QPushButton:hover { background: #FFF3EA; }"
        )
        self.sidebar_toggle.clicked.connect(self._toggle_sidebar)
        body.addWidget(self.sidebar_toggle)

        sidebar = QFrame()
        sidebar.setFixedWidth(312)
        sidebar.setStyleSheet(
            "QFrame { background: #FFFDFB; border-left: 1px solid #F5EBE4; }"
        )
        side_layout = QVBoxLayout(sidebar)
        side_layout.setContentsMargins(16, 16, 16, 16)
        side_layout.setSpacing(10)

        self.title_label = label("#", "h2")
        self.title_label.setWordWrap(True)
        self.site_label = label("", "dim")
        self.meta_label = label("", "muted", wrap=True)
        self.meta_label.setStyleSheet("font-size: 12px;")
        side_layout.addWidget(self.title_label)
        side_layout.addWidget(self.site_label)
        side_layout.addWidget(self.meta_label)
        side_layout.addWidget(label("标签", "dim"))

        self.tags_scroll = QScrollArea()
        self.tags_scroll.setWidgetResizable(True)
        self.tags_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.tags_scroll.setStyleSheet("QScrollArea { background: transparent; }")
        self.tags_container = QWidget()
        self.tags_flow = FlowLayout(
            self.tags_container, margin=0, h_spacing=6, v_spacing=6
        )
        self.tags_scroll.setWidget(self.tags_container)
        side_layout.addWidget(self.tags_scroll, 1)
        self.tag_hint = label("点击标签可按该标签重新搜索", "dim")
        self.tag_hint.setWordWrap(True)
        side_layout.addWidget(self.tag_hint)
        self.download_btn = text_button("下载原文件", "download", cls="primary")
        self.download_btn.setToolTip("保存站点提供的原图/原文件")
        self.download_btn.clicked.connect(
            lambda: self._download_current("file")
        )
        side_layout.addWidget(self.download_btn)
        self.sidebar = sidebar
        body.addWidget(sidebar)
        root.addLayout(body, 1)

    def _install_shortcuts(self) -> None:
        self._shortcuts = []
        for sequence, callback in (
            ("Left", lambda: self._step(-1)),
            ("Right", lambda: self._step(1)),
            ("Up", lambda: self._step_outer(-1)),
            ("Down", lambda: self._step_outer(1)),
            ("Space", self._toggle_video_play),
            ("+", lambda: self.canvas.zoom_by(1.2)),
            ("=", lambda: self.canvas.zoom_by(1.2)),
            ("-", lambda: self.canvas.zoom_by(1 / 1.2)),
            ("0", lambda: self.canvas.fit()),
            ("1", lambda: self.canvas.actual_size()),
            ("F", lambda: self.canvas.fit()),
            ("F11", self._toggle_fullscreen),
            ("Esc", self._handle_escape),
            ("S", lambda: self.sr_btn.toggle()),
        ):
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.activated.connect(callback)
            self._shortcuts.append(shortcut)

    # -- volume ----------------------------------------------------------
    def _restore_volume(self) -> None:
        try:
            volume = int(self.ctx.settings.get("gallery_video_volume", 80) or 80)
        except Exception:
            volume = 80
        volume = max(0, min(100, volume))
        self._volume_before_mute = max(1, volume)
        self.volume_slider.blockSignals(True)
        self.volume_slider.setValue(volume)
        self.volume_slider.blockSignals(False)
        self._apply_volume(volume)

    def _apply_volume(self, volume: int) -> None:
        volume = max(0, min(100, int(volume)))
        if self._audio is not None:
            self._audio.setVolume(volume / 100.0)
            self._audio.setMuted(volume == 0)
        self.mute_btn.setIcon(
            icon("volume_off" if volume == 0 else "volume", "#8C6B5A", 14)
        )
        self.mute_btn.setToolTip("取消静音" if volume == 0 else "静音")

    def _on_volume_changed(self, value: int) -> None:
        self._apply_volume(value)
        if value > 0:
            self._volume_before_mute = value

    def _toggle_mute(self) -> None:
        current = self.volume_slider.value()
        if current > 0:
            self._volume_before_mute = current
            self.volume_slider.setValue(0)
        else:
            self.volume_slider.setValue(
                max(1, min(100, self._volume_before_mute))
            )
        self._save_volume()

    def _adjust_volume(self, delta: int) -> None:
        self.volume_slider.setValue(
            max(0, min(100, self.volume_slider.value() + int(delta)))
        )
        self._save_volume()
        self._show_video_controls()

    def _save_volume(self) -> None:
        try:
            self.ctx.settings.set(
                "gallery_video_volume", self.volume_slider.value()
            )
            self.ctx.settings.save()
        except Exception:
            pass

    # -- floating overlays -----------------------------------------------
    def _position_overlays(self) -> None:
        canvas_box = getattr(self, "canvas_box", None)
        if canvas_box is None:
            return
        margin = 12
        hint_h = self.hint.height() if hasattr(self, "hint") else 0
        bottom = max(0, canvas_box.height() - hint_h - 10)
        width = max(0, canvas_box.width() - margin * 2)
        controls = getattr(self, "video_controls", None)
        strip = getattr(self, "album_strip", None)
        control_h = (
            controls.height() if controls is not None and controls.isVisible() else 0
        )
        strip_h = strip.height() if strip is not None and strip.isVisible() else 0
        if control_h:
            controls.setFixedWidth(width)
            controls.move(margin, bottom - control_h)
            controls.raise_()
        if strip_h:
            gap = 6 if control_h else 0
            strip.setFixedWidth(width)
            strip.move(margin, bottom - control_h - gap - strip_h)
            strip.raise_()
        self._resize_video_item()

    def _resize_video_item(self) -> None:
        item = getattr(self, "video_item", None)
        view = getattr(self, "video_widget", None)
        if item is None or view is None:
            return
        size = view.viewport().size()
        if size.width() > 0 and size.height() > 0:
            item.setSize(QSizeF(size.width(), size.height()))

    # -- fullscreen ------------------------------------------------------
    def _toggle_fullscreen(self) -> None:
        if self._fullscreen or self.isFullScreen():
            self._exit_fullscreen()
        else:
            self._enter_fullscreen()

    def _enter_fullscreen(self) -> None:
        if self._fullscreen:
            return
        self._window_state_before_fs = self.windowState()
        self._geometry_before_fs = self.geometry()
        self._fullscreen = True
        self._strip_hover = False
        self._video_controls_hover = False
        # Pure immersive view: the strip is hidden until the pointer moves
        # into the bottom hover zone.
        self.album_strip.hide()
        if self._fullscreen_chrome is not None:
            self._fullscreen_chrome.enter()
        self.showFullScreen()
        QTimer.singleShot(0, self._show_fullscreen_overlays)
        self.fullscreen_btn.setIcon(icon("minimize", "#8C6B5A", 15))
        self.fullscreen_btn.setToolTip("退出全屏（F11 / Esc / 双击图片）")
        self.video_fullscreen_btn.setIcon(icon("minimize", "#8C6B5A", 14))
        self.video_fullscreen_btn.setToolTip("退出全屏播放（F11 / Esc）")

    def _exit_fullscreen(self) -> None:
        if not self._fullscreen and not self.isFullScreen():
            return
        self._fullscreen = False
        self.showNormal()
        if self._geometry_before_fs is not None:
            self.setGeometry(self._geometry_before_fs)
        state = self._window_state_before_fs
        if state is not None and state & Qt.WindowMaximized:
            self.showMaximized()
        if self._fullscreen_chrome is not None:
            self._fullscreen_chrome.exit()
        self._update_strip_hover()
        self._show_video_controls()
        self._geometry_before_fs = None
        self._window_state_before_fs = None
        self.fullscreen_btn.setIcon(icon("maximize", "#8C6B5A", 15))
        self.fullscreen_btn.setToolTip("全屏（F11 / 双击图片）")
        self.video_fullscreen_btn.setIcon(icon("maximize", "#8C6B5A", 14))
        self.video_fullscreen_btn.setToolTip("全屏播放（F11）")

    def _show_fullscreen_overlays(self) -> None:
        # The album strip stays hidden until the pointer enters the bottom
        # hover zone; video controls remain visible during playback.
        self._show_video_controls()

    # -- tag visibility --------------------------------------------------
    def _relayout_tags(self) -> None:
        width = self.tags_scroll.viewport().width()
        if width < 160:
            width = max(160, self.sidebar.width() - 32)
        self.tags_container.setFixedWidth(width)
        self.tags_flow.invalidate()
        self.tags_container.setMinimumHeight(
            max(40, self.tags_flow.heightForWidth(width))
        )

    def _toggle_sidebar(self) -> None:
        self._set_sidebar_visible(not self.sidebar.isVisible())

    def _set_sidebar_visible(self, visible: bool) -> None:
        visible = bool(visible)
        self.sidebar.setVisible(visible)
        self.sidebar_toggle.setIcon(
            icon("chevron_right" if visible else "chevron_left", "#8C6B5A", 14)
        )
        self.sidebar_toggle.setToolTip(
            "隐藏右侧详情" if visible else "显示右侧详情"
        )
        if visible:
            self._relayout_tags()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        apply_dark_titlebar(self)

    # ------------------------------------------------------------------
    def _current(self) -> GalleryPost | None:
        if 0 <= self._index < len(self._posts):
            return self._posts[self._index]
        return None

    def _current_image(self) -> GalleryImage | None:
        post = self._current()
        if post is None:
            return None
        if post.images:
            index = max(0, min(self._image_index, len(post.images) - 1))
            return post.images[index]
        return GalleryImage(
            preview_url=post.preview_url,
            sample_url=post.sample_url,
            file_url=post.file_url,
            width=post.width,
            height=post.height,
            file_ext=post.file_ext,
            file_size=post.file_size,
            media_type="video" if _is_video_ext(post.file_ext) else "image",
        )

    def _display_post(self) -> GalleryPost | None:
        """Return a synthetic post for the currently selected image."""
        post = self._current()
        image = self._current_image()
        if post is None or image is None:
            return post
        if not post.images:
            return post
        index = max(0, min(self._image_index, len(post.images) - 1))
        return replace(
            post,
            id=f"{post.id}-{index + 1}",
            preview_url=image.preview_url or post.preview_url,
            sample_url=image.sample_url or post.sample_url,
            file_url=image.file_url or post.file_url,
            width=image.width or post.width,
            height=image.height or post.height,
            file_ext=image.file_ext or post.file_ext,
            file_size=image.file_size or post.file_size,
            images=(),
        )

    def _step_outer(self, delta: int) -> None:
        count = len(self._posts)
        if count <= 1:
            return
        self._index = (self._index + delta) % count
        self._load(self._index, 0)

    def _step(self, delta: int) -> None:
        """Left/Right walk the images; album edges continue into the next entry.

        Reaching the last image and pressing Right opens the next album at its
        first image (and, symmetrically, Left from the first image opens the
        previous album at its last image) instead of wrapping inside the same
        album.
        """
        post = self._current()
        if post is None:
            return
        count = len(post.images)
        if count:
            target = self._image_index + delta
            if 0 <= target < count:
                self._image_index = target
                self._load(self._index, target)
                return
        target_index = self._index + delta
        if not (0 <= target_index < len(self._posts)):
            # End of the loaded list: stay put rather than jumping back to the
            # first album of the grid.
            return
        neighbour = self._posts[target_index]
        neighbour_count = len(neighbour.images)
        image_index = 0 if delta > 0 else max(0, neighbour_count - 1)
        self._load(target_index, image_index)

    def _load(self, index: int, image_index: int = 0) -> None:
        if not self._posts:
            return
        self._index = max(0, min(index, len(self._posts) - 1))
        post = self._posts[self._index]
        count = len(post.images)
        self._image_index = max(0, min(int(image_index), max(0, count - 1)))
        self._album_mode = count > 1
        self._token += 1
        token = self._token
        if self._album_mode:
            self.position_label.setText(
                f"{self._index + 1} / {len(self._posts)}"
                f"  ·  {self._image_index + 1} / {count}"
            )
        else:
            self.position_label.setText(f"{self._index + 1} / {len(self._posts)}")
        self.sr_btn.blockSignals(True)
        self.sr_btn.setChecked(False)
        self.sr_btn.setEnabled(False)
        self.sr_btn.blockSignals(False)
        self._sr_pixmap = None
        self._source_bytes = b""
        self._source_is_sample = False
        self._sr_retries = 0
        self._sr_post = None
        image = self._current_image()
        display = self._display_post() or post
        self._stop_video()
        self._update_sidebar(post, image)
        self._update_album_strip(post)
        if (
            image is not None
            and image.is_video
            and (image.file_url or image.sample_url)
        ):
            self._load_video(post, image)
            return
        self.canvas.clear_image()
        self._set_status("正在加载原图…", busy=True)
        cached = self._cache.get(display.key)
        if cached is not None:
            self._cache.move_to_end(display.key)
            image_data, data, is_sample = cached
            self._source_bytes = data
            self._source_is_sample = is_sample
            self._apply_image(
                token, post, display, image_data, cached=True
            )
            return
        self._request_placeholder(token, display)
        run_async(
            self._fetch,
            post,
            display,
            self._image_index,
            on_result=lambda payload: self._on_fetched(token, payload),
            on_error=lambda message: self._on_fetch_failed(token, message),
            pool=self.ctx.gallery.pool,
        )

    # -- video playback ---------------------------------------------------
    def _video_status_text(self, image: GalleryImage) -> str:
        size = (
            f"{image.width}×{image.height}"
            if image.width > 0 and image.height > 0
            else ""
        )
        return f"视频{' · ' + size if size else ''} · Space 播放/暂停"

    def _load_video(self, post: GalleryPost, image: GalleryImage) -> None:
        self.canvas.clear_image()
        self._original = None
        if self._player is None or self.video_widget is None:
            self._set_status("当前构建不支持视频播放", error=True)
            self.media_stack.setCurrentWidget(self.canvas)
            self.play_btn.hide()
            self.video_controls.hide()
            return
        url = image.file_url or image.sample_url
        if not url:
            self._set_status("视频地址为空", error=True)
            return
        self._stop_video()
        self._video_seq += 1
        token = self._video_seq
        self.media_stack.setCurrentWidget(self.video_widget)
        self._resize_video_item()
        self.play_btn.show()
        self.video_slider.setRange(0, 0)
        self.video_slider.setValue(0)
        self.video_slider.setEnabled(False)
        self.video_time.setText("00:00 / 00:00")
        self._show_video_controls()
        self.sr_btn.setEnabled(False)
        self._set_status(self._video_status_text(image), busy=False)
        self.hint.setText(
            "↑ / ↓ 切换条目   ← / → 切换图片/视频   点击画面或 Space 暂停   "
            "滚轮调音量   F11 全屏   Esc 关闭"
        )
        self._maybe_load_detail(post)
        adapter = self.ctx.gallery.adapter(post.site)
        if image.embed_url:
            resolver = getattr(adapter, "resolve_video_url", None)
            if resolver is None:
                self._set_status("该站点暂不支持嵌入式视频", error=True)
                return
            run_async(
                resolver,
                image.embed_url,
                on_result=lambda url: self._on_video_stream_ready(
                    token, post, url
                ),
                on_error=lambda message: self._on_video_file_failed(token, message),
                pool=self.ctx.gallery.pool,
            )
            return
        run_async(
            self._fetch_video_file,
            post.site,
            url,
            adapter.referer,
            image.file_ext,
            token,
            on_result=lambda path: self._on_video_file_ready(token, path),
            on_error=lambda message: self._on_video_file_failed(token, message),
            pool=self.ctx.gallery.pool,
        )

    def _fetch_video_file(
        self, site: str, url: str, referer: str, ext: str, token: int
    ) -> str:
        """Use the app's HTTP stack so cookies/proxy/UA also apply to video."""
        suffix = (ext or "mp4").lower().lstrip(".") or "mp4"
        if suffix not in ("mp4", "webm", "mov", "m4v"):
            suffix = "mp4"
        cache = getattr(self.ctx.gallery, "media_cache", None)
        if cache is not None:
            cached = cache.path_for(site, url, suffix)
            if cached.exists() and cached.stat().st_size > 32:
                return str(cached)
        else:
            GALLERY_TMP_DIR.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:20]
            cached = GALLERY_TMP_DIR / f"gallery_video_{digest}_{token}.{suffix}"
        data = self.ctx.gallery.http.get_bytes(
            site,
            url,
            referer=referer,
            timeout=(8.0, 120.0),
            retries=1,
        )
        if len(data) < 32:
            raise RuntimeError("视频文件为空")
        if cache is not None:
            path = cache.put(site, url, suffix, data)
            if path is not None:
                return str(path)
        cached.parent.mkdir(parents=True, exist_ok=True)
        cached.write_bytes(data)
        return str(cached)

    def _on_video_file_ready(self, token: int, path: str) -> None:
        if token != self._video_seq or getattr(self, "_closing", False):
            return
        image = self._current_image()
        if image is None or not image.is_video:
            return
        self._video_temp_path = Path(path)
        self._player.setSource(QUrl.fromLocalFile(path))
        self._player.play()
        self._show_video_controls()
        self._set_status(self._video_status_text(image), busy=False)
        self._sync_video_button()

    def _on_video_file_failed(self, token: int, message: str) -> None:
        if token != self._video_seq or getattr(self, "_closing", False):
            return
        self._set_status(f"视频获取失败：{message}", error=True)
        self.play_btn.setIcon(icon("play", "#8C6B5A", 15))
        if hasattr(self, "video_play_btn"):
            self.video_play_btn.setIcon(icon("play", "#8C6B5A", 14))

    def _on_video_stream_ready(
        self, token: int, post: GalleryPost, url: str
    ) -> None:
        if token != self._video_seq or getattr(self, "_closing", False):
            return
        image = self._current_image()
        if image is None or not image.is_video:
            return
        source = url
        if ".m3u8" in url.lower():
            try:
                adapter = self.ctx.gallery.adapter(post.site)
                proxy = HlsProxy(
                    self.ctx.gallery.http,
                    post.site,
                    adapter.referer,
                    url,
                    media_cache=getattr(self.ctx.gallery, "media_cache", None),
                )
                proxy.start()
                self._hls_proxy = proxy
                source = proxy.url
            except Exception:
                log.warning("HLS 代理启动失败，尝试直接播放", exc_info=True)
        self._player.setSource(QUrl(source))
        self._player.play()
        self._show_video_controls()
        self._set_status(self._video_status_text(image), busy=False)
        self._sync_video_button()

    def _discard_video_file(self, path: str | Path | None) -> None:
        if not path:
            return
        try:
            target = Path(path)
            if target.exists():
                target.unlink()
        except Exception:
            pass

    def _stop_video(self) -> None:
        self._video_seq += 1
        if self._player is not None:
            try:
                self._player.stop()
                self._player.setSource(QUrl())
            except Exception:
                pass
        if hasattr(self, "media_stack"):
            self.media_stack.setCurrentWidget(self.canvas)
        if hasattr(self, "play_btn"):
            self.play_btn.hide()
        if hasattr(self, "video_controls"):
            self.video_controls.hide()
            self.video_slider.dragging = False
            self.video_slider.setRange(0, 0)
            self.video_slider.setValue(0)
            self.video_slider.setEnabled(False)
            self.video_time.setText("00:00 / 00:00")
        self._pending_seek = None
        self._pending_seek_deadline = 0.0
        self._seek_retry_active = False
        self._video_controls_hover = False
        if hasattr(self, "_overlay_hide_timer"):
            self._overlay_hide_timer.stop()
        self._position_overlays()
        if self._hls_proxy is not None:
            self._hls_proxy.stop()
            self._hls_proxy = None
        self._video_temp_path = None

    def _toggle_video_play(self) -> None:
        if self._player is None:
            return
        image = self._current_image()
        if image is None or not image.is_video:
            return
        if not self._player.source().isEmpty():
            if self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
                self._player.pause()
            else:
                self._player.play()

    def _sync_video_button(self, state=None) -> None:
        if (
            self._player is None
            or not hasattr(self, "play_btn")
            or getattr(self, "_closing", False)
        ):
            return
        image = self._current_image()
        if image is None or not image.is_video:
            return
        playing = (
            self._player.playbackState()
            == QMediaPlayer.PlaybackState.PlayingState
        )
        self.play_btn.setIcon(icon("pause" if playing else "play", "#8C6B5A", 15))
        self.play_btn.setToolTip(
            "暂停视频（Space）" if playing else "播放视频（Space）"
        )
        if hasattr(self, "video_play_btn"):
            self.video_play_btn.setIcon(
                icon("pause" if playing else "play", "#8C6B5A", 14)
            )
            self.video_play_btn.setToolTip(
                "暂停视频（Space）" if playing else "播放视频（Space）"
            )

    @staticmethod
    def _format_media_time(ms: int) -> str:
        seconds = max(0, int(ms) // 1000)
        hours, remainder = divmod(seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        if hours:
            return f"{hours:d}:{minutes:02d}:{seconds:02d}"
        return f"{minutes:02d}:{seconds:02d}"

    def _update_video_time(self, position: int, duration: int) -> None:
        self.video_time.setText(
            f"{self._format_media_time(position)} / "
            f"{self._format_media_time(duration)}"
        )

    def _on_video_position(self, position: int) -> None:
        if getattr(self, "_closing", False):
            return
        if getattr(self, "video_slider", None) is None:
            return
        if self.video_slider.dragging:
            return
        duration = max(0, self._player.duration()) if self._player else 0
        display = self._pending_seek if self._pending_seek is not None else max(0, int(position))
        self.video_slider.setValue(display)
        self._update_video_time(display, duration)

    def _on_video_duration(self, duration: int) -> None:
        if getattr(self, "_closing", False) or not hasattr(self, "video_slider"):
            return
        duration = max(0, int(duration))
        self.video_slider.setRange(0, duration)
        self.video_slider.setEnabled(duration > 0)
        position = self._player.position() if self._player else 0
        self._update_video_time(position, duration)
        if duration > 0:
            self._show_video_controls()
            if self._pending_seek is not None:
                self._try_apply_seek()

    def _seek_video(self, value: int) -> None:
        """Queue a seek and apply it as soon as the media backend accepts it."""
        if self._player is None:
            return
        target = max(0, int(value))
        self._pending_seek = target
        self._pending_seek_deadline = time.monotonic() + 10.0
        duration = max(0, self._player.duration())
        self._update_video_time(target, duration)
        self._try_apply_seek()

    def _try_apply_seek(self) -> None:
        if getattr(self, "_closing", False) or self._player is None:
            self._pending_seek = None
            return
        target = self._pending_seek
        if target is None:
            return
        if time.monotonic() > self._pending_seek_deadline:
            self._pending_seek = None
            return
        status = self._player.mediaStatus()
        ready = QMediaPlayer is not None and status in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
            QMediaPlayer.MediaStatus.BufferingMedia,
            QMediaPlayer.MediaStatus.StalledMedia,
            QMediaPlayer.MediaStatus.EndOfMedia,
        )
        if ready:
            try:
                self._player.setPosition(target)
            except Exception:
                pass
            if abs(int(self._player.position()) - target) <= 1500:
                self._pending_seek = None
                return
        if not self._seek_retry_active:
            self._seek_retry_active = True
            QTimer.singleShot(150, self._on_seek_retry)

    def _on_seek_retry(self) -> None:
        self._seek_retry_active = False
        self._try_apply_seek()

    def _on_video_error(self, *_args) -> None:
        if self._player is None or getattr(self, "_closing", False):
            return
        image = self._current_image()
        if image is None or not image.is_video:
            return
        message = self._player.errorString() or "视频播放失败"
        self._set_status(message, error=True)
        self.play_btn.setIcon(icon("play", "#8C6B5A", 15))
        if hasattr(self, "video_play_btn"):
            self.video_play_btn.setIcon(icon("play", "#8C6B5A", 14))

    # -- album thumbnail strip -------------------------------------------
    def _clear_album_strip(self) -> None:
        self._strip_hover = False
        for button in self._album_buttons:
            button.setParent(None)
            button.deleteLater()
        self._album_buttons.clear()
        while self.album_layout.count():
            item = self.album_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self.album_inner.adjustSize()
        self.album_strip.hide()
        self._position_overlays()

    def _strip_available(self, post: GalleryPost | None) -> bool:
        if post is None or not post.images:
            return False
        return len(post.images) > 1 or any(
            image.is_video for image in post.images
        )

    def _update_album_strip(self, post: GalleryPost) -> None:
        if not self._strip_available(post):
            self._album_key = ""
            self._clear_album_strip()
            return
        rebuilt = (
            self._album_key != post.key
            or len(self._album_buttons) != len(post.images)
        )
        was_visible = self.album_strip.isVisible()
        hovered = self._strip_hover
        if rebuilt:
            self._album_key = post.key
            self._clear_album_strip()
            # _clear_album_strip() drops the hover latch; preserve it so a
            # mouse resting on the strip does not start the hide countdown.
            self._strip_hover = hovered
            self.album_strip.setVisible(False)
            adapter = self.ctx.gallery.adapter(post.site)
            for index, image in enumerate(post.images):
                button = QPushButton()
                button.setFixedSize(60, 74)
                button.setIconSize(QSize(54, 54))
                button.setCursor(Qt.PointingHandCursor)
                button.setToolTip(
                    f"{'▶ 视频' if image.is_video else '图片'}"
                    f" · {index + 1} / {len(post.images)}"
                )
                button.installEventFilter(self)
                button.clicked.connect(
                    lambda _checked=False, i=index: self._select_album_image(i)
                )
                self.album_layout.addWidget(button)
                self._album_buttons.append(button)
                url = image.preview_url or image.sample_url or image.file_url
                if url:
                    self.ctx.gallery.thumbs.request(
                        post.site,
                        url,
                        referer=adapter.referer,
                        bucket=120,
                        callback=lambda pixmap, b=button, video=image.is_video: self._set_album_thumb(
                            b, pixmap, video
                        ),
                    )
                else:
                    self._set_album_thumb(button, None, image.is_video)
            self.album_layout.addStretch(1)
            self.album_inner.adjustSize()
        self._album_position_for(post)
        self._highlight_album()
        self._position_overlays()
        if rebuilt and was_visible:
            # Rebuilding the buttons hid the strip.  Restore it only because it
            # was already on screen; a hidden strip is never revealed here.
            # Keyboard navigation must not wake it - only mouse activity does.
            self._show_album_strip()

    def _set_album_thumb(
        self, button: QPushButton, pixmap: QPixmap | None, video: bool = False
    ) -> None:
        try:
            if pixmap is None or pixmap.isNull():
                pixmap = QPixmap(54, 54)
                pixmap.fill(QColor("#FFF3EA"))
            else:
                pixmap = pixmap.scaled(
                    54,
                    54,
                    Qt.KeepAspectRatio,
                    Qt.SmoothTransformation,
                )
            if video:
                painter = QPainter(pixmap)
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(232, 132, 60, 235))
                painter.drawEllipse(QRectF(31, 31, 20, 20))
                painter.setPen(QColor("#FFFFFF"))
                painter.drawText(QRectF(31, 31, 20, 20), Qt.AlignmentFlag.AlignCenter, "▶")
                painter.end()
            button.setIcon(QIcon(pixmap))
        except RuntimeError:
            pass

    def _album_position_for(self, post: GalleryPost) -> None:
        count = len(post.images)
        self.album_position.setText(
            f"{self._image_index + 1} / {count}" if count else ""
        )

    def _highlight_album(self, *, scroll: bool = True) -> None:
        for index, button in enumerate(self._album_buttons):
            current = index == self._image_index
            button.setStyleSheet(
                "QPushButton { background: #FDF5EF;"
                " border: 1px solid #F5EBE4;"
                " border-radius: 7px; padding: 2px; }"
                "QPushButton:hover { border-color: #E8843C; }"
                + (
                    "QPushButton { border: 2px solid #E8843C;"
                    " background: #FFF3EA; }"
                    if current
                    else ""
                )
            )
        if scroll and 0 <= self._image_index < len(self._album_buttons):
            self.album_scroll.ensureWidgetVisible(
                self._album_buttons[self._image_index], 12, 0
            )

    def _select_album_image(self, index: int) -> None:
        self._image_index = max(0, min(int(index), len(self._album_buttons) - 1))
        self._load(self._index, self._image_index)

    def _show_album_strip(self) -> None:
        """Show the strip only while the pointer is in the bottom hover zone."""
        self._update_strip_hover()

    def _update_strip_hover(self) -> None:
        post = self._current()
        if not self._strip_available(post):
            if self.album_strip.isVisible():
                self.album_strip.hide()
                self._position_overlays()
            return
        was_visible = self.album_strip.isVisible()
        local = self.canvas_box.mapFromGlobal(QCursor.pos())
        zone_top = self.canvas_box.height() - self.hint.height() - 110
        in_bottom_zone = (
            0 <= local.x() <= self.canvas_box.width()
            and zone_top <= local.y() <= self.canvas_box.height()
        )
        strip_hovered = self._strip_hover or self.album_strip.underMouse()
        visible = bool(in_bottom_zone or strip_hovered)
        self.album_strip.setVisible(visible)
        if visible:
            self._album_position_for(post)
            self._highlight_album(scroll=not was_visible)
        self._position_overlays()

    def _show_video_controls(self) -> None:
        image = self._current_image()
        if image is None or not image.is_video or self._player is None:
            return
        self.video_controls.show()
        self._sync_video_button()
        self._position_overlays()
        self._overlay_hide_timer.start(2600)

    def _hide_floating_overlays(self) -> None:
        if getattr(self, "_closing", False):
            return
        controls_hovered = self._video_controls_hover or self.video_controls.underMouse()
        strip_hovered = self._strip_hover or self.album_strip.underMouse()
        if controls_hovered or strip_hovered:
            self._overlay_hide_timer.start(1200)
            return
        if self.video_controls.isVisible():
            self.video_controls.hide()
        self._update_strip_hover()
        self._position_overlays()

    def _note_mouse_activity(self) -> None:
        self._update_strip_hover()
        image = self._current_image()
        if image is not None and image.is_video:
            self._show_video_controls()

    def eventFilter(self, obj, event) -> bool:
        if getattr(self, "_closing", False):
            return False
        try:
            etype = event.type()
            strip_objects = (
                self.album_strip,
                self.album_scroll.viewport(),
                self.album_inner,
            )
            control_objects = (
                self.video_controls,
                self.video_slider,
                self.video_play_btn,
                self.video_time,
                self.video_fullscreen_btn,
            )
            inside_strip = obj in strip_objects or self.album_strip.isAncestorOf(obj)
            inside_controls = (
                obj in control_objects
                or self.video_controls.isAncestorOf(obj)
            )
            video_surface = (
                self.video_widget.viewport()
                if self.video_widget is not None
                else None
            )
            if etype == QEvent.Type.Resize and obj is self.canvas_box:
                self._position_overlays()
            elif (
                etype == QEvent.Type.MouseButtonRelease
                and obj in (self.video_widget, video_surface)
                and event.button() == Qt.MouseButton.LeftButton
            ):
                image = self._current_image()
                if image is not None and image.is_video:
                    self._toggle_video_play()
                    self._note_mouse_activity()
                    event.accept()
                    return True
            elif etype == QEvent.Type.Wheel and obj in (self.video_widget, video_surface):
                image = self._current_image()
                if image is not None and image.is_video:
                    delta = event.angleDelta().y() or event.angleDelta().x()
                    self._adjust_volume(5 if delta > 0 else -5)
                    event.accept()
                    return True
            elif etype == QEvent.Type.Wheel and inside_strip:
                # Turn vertical wheel deltas into horizontal browsing when the
                # pointer is over the album strip.
                bar = self.album_scroll.horizontalScrollBar()
                pixel = event.pixelDelta()
                angle = event.angleDelta()
                delta = (
                    pixel.y()
                    or pixel.x()
                    or angle.y()
                    or angle.x()
                )
                if delta:
                    bar.setValue(bar.value() - int(delta))
                self._note_mouse_activity()
                event.accept()
                return True
            if etype == QEvent.Type.MouseMove:
                self._note_mouse_activity()
            elif etype == QEvent.Type.Enter and inside_strip:
                self._strip_hover = True
                self._update_strip_hover()
            elif etype == QEvent.Type.Enter and inside_controls:
                self._video_controls_hover = True
                self._show_video_controls()
            elif etype == QEvent.Type.Leave and inside_strip:
                self._strip_hover = False
                self._update_strip_hover()
            elif etype == QEvent.Type.Leave and inside_controls:
                self._video_controls_hover = False
            elif etype == QEvent.Type.Leave and obj is self.canvas_box:
                self._update_strip_hover()
        except RuntimeError:
            return False
        return super().eventFilter(obj, event)

    def mouseMoveEvent(self, event) -> None:
        self._note_mouse_activity()
        super().mouseMoveEvent(event)

    def _request_placeholder(self, token: int, post: GalleryPost) -> None:
        url = post.preview_url or post.sample_url
        if not url:
            return
        adapter = self.ctx.gallery.adapter(post.site)
        self.ctx.gallery.thumbs.request(
            post.site,
            url,
            referer=adapter.referer,
            bucket=480,
            callback=lambda pixmap: self._show_placeholder(token, pixmap),
        )

    def _show_placeholder(self, token: int, pixmap: QPixmap | None) -> None:
        if token != self._token or self._original is not None:
            return
        if pixmap is None or pixmap.isNull():
            return
        self.canvas.set_image(pixmap)
        self._set_status("正在加载原图…（先显示预览）", busy=True)

    def _fetch(
        self, post: GalleryPost, display: GalleryPost, image_index: int
    ) -> tuple[GalleryPost, GalleryPost, int, QImage, bytes, bool]:
        adapter = self.ctx.gallery.adapter(post.site)
        current = self._details.get(post.key, post)
        needs_detail = (
            adapter.capabilities.detail
            and (not current.file_url or current.width <= 0 or not current.tags)
        )
        if needs_detail:
            try:
                current = adapter.detail(current)
                self._details[current.key] = current
            except Exception:
                current = post
        url = display.file_url or display.sample_url or display.preview_url
        if not url:
            raise RuntimeError("该作品没有可用的原图地址")
        cache = getattr(self.ctx.gallery, "media_cache", None)
        ext = display.file_ext or post.file_ext or "jpg"
        data = cache.get(current.site, url, ext) if cache is not None else None
        is_sample = False
        if data is None:
            try:
                data = self.ctx.gallery.http.get_bytes(
                    current.site,
                    url,
                    referer=adapter.referer,
                    timeout=(5.0, 30.0),
                    retries=2,
                )
            except Exception:
                fallback = display.sample_url or display.preview_url
                if not fallback or fallback == url:
                    raise
                url = fallback
                ext = display.file_ext or post.file_ext or "jpg"
                data = cache.get(current.site, url, ext) if cache is not None else None
                if data is None:
                    data = self.ctx.gallery.http.get_bytes(
                        current.site,
                        fallback,
                        referer=adapter.referer,
                        timeout=(5.0, 25.0),
                        retries=1,
                    )
                is_sample = True
        image = _decode_image(data)
        if image.isNull():
            raise RuntimeError("原图解码失败，可能被站点拦截")
        if cache is not None and data:
            cache.put(current.site, url, ext, data)
        return current, display, image_index, image, data, is_sample

    def _on_fetched(self, token: int, payload) -> None:
        if token != self._token:
            return
        post, display, image_index, image, data, is_sample = payload
        if 0 <= self._index < len(self._posts):
            self._posts[self._index] = post
        self._details[post.key] = post
        self._source_bytes = data
        self._source_is_sample = bool(is_sample)
        self._apply_image(token, post, display, image, cached=False)

    def _on_fetch_failed(self, token: int, message: str) -> None:
        if token != self._token:
            return
        self._set_status(message, busy=False, error=True)
        self.hint.setText("加载失败 · 可点击右上角在原站查看")
        self.spinner.stop()
        post = self._current()
        if (
            post is not None
            and "人机验证" in (message or "")
            and post.site not in self._verify_sites
            and bool(self.ctx.settings.get("gallery_auto_verify", True))
        ):
            self._verify_sites.add(post.site)
            try:
                accepted = self.ctx.gallery.open_verification(
                    post.site, self, f"{self.ctx.gallery.adapter(post.site).base_url}/"
                )
            except Exception:
                accepted = False
            if accepted:
                self._load(self._index, self._image_index)

    def _apply_image(
        self,
        token: int,
        post: GalleryPost,
        display: GalleryPost,
        image: QImage,
        *,
        cached: bool = False,
    ) -> None:
        if token != self._token or image.isNull():
            return
        if post.is_album and not self._album_mode:
            self._album_mode = True
            self._image_index = 0
            self.position_label.setText(
                f"{self._index + 1} / {len(self._posts)}"
                f"  ·  1 / {len(post.images)}"
            )
        if self._strip_available(post):
            self._update_album_strip(post)
        if post.images:
            selected = post.images[min(self._image_index, len(post.images) - 1)]
            if selected.is_video and (selected.file_url or selected.sample_url):
                self._load_video(post, selected)
                return
        pixmap = QPixmap.fromImage(image)
        self._original = pixmap
        self.canvas.set_image(pixmap)
        if not cached:
            self._cache[display.key] = (
                image,
                self._source_bytes,
                self._source_is_sample,
            )
            while len(self._cache) > 2:
                self._cache.popitem(last=False)
        album_text = ""
        if post.is_album:
            album_text = f" · {self._image_index + 1}/{len(post.images)}"
        if self._source_is_sample:
            self._set_status(
                f"预览图 · {pixmap.width()}×{pixmap.height()}{album_text}"
                "（原图加载失败）"
            )
        else:
            self._set_status(
                f"原图 · {pixmap.width()}×{pixmap.height()}{album_text}",
                busy=False,
            )
        self._update_sidebar(post, self._current_image())
        self.sr_btn.setEnabled(
            not self._source_is_sample
            and self._upscale.available(self._sr_options(display))
        )
        if post.is_album:
            hint = (
                "↑ / ↓ 切换图集   ← / → 切换图片（到头换图集）  +/- 缩放   "
                "F11 全屏   S 超分   Esc 关闭"
            )
        else:
            hint = (
                "← / → 切换   +/- 缩放   0 适应   1 原始像素   "
                "F11 全屏   S 超分   Esc 关闭"
            )
        self.hint.setText(f"{hint}   ·   {post.site}")
        self._maybe_load_detail(post)

    def _maybe_load_detail(self, post: GalleryPost) -> None:
        adapter = self.ctx.gallery.adapter(post.site)
        if not adapter.capabilities.detail:
            return
        if post.key in self._details or (post.tags and post.tag_types):
            return
        run_async(
            self._fetch_detail,
            post,
            on_result=lambda detailed: self._apply_detail(post.key, detailed),
            on_error=lambda _message: None,
            pool=self.ctx.gallery.pool,
        )

    def _fetch_detail(self, post: GalleryPost) -> GalleryPost:
        try:
            return self.ctx.gallery.detail(post.site, post)
        except Exception:
            return post

    def _apply_detail(self, key: str, detailed: GalleryPost) -> None:
        if detailed.key != key:
            return
        self._details[key] = detailed
        current = self._current()
        if current is not None and current.key == key:
            if 0 <= self._index < len(self._posts):
                self._posts[self._index] = detailed
            if detailed.is_album:
                self._album_mode = True
                self._image_index = min(
                    self._image_index, len(detailed.images) - 1
                )
                self.position_label.setText(
                    f"{self._index + 1} / {len(self._posts)}"
                    f"  ·  {self._image_index + 1} / {len(detailed.images)}"
                )
            self._update_album_strip(detailed)
            self._update_sidebar(detailed, self._current_image())

    # ------------------------------------------------------------------
    def _on_tags_ready(self) -> None:
        post = self._current()
        if post is not None:
            self._update_sidebar(post, self._current_image())

    def _update_sidebar(
        self, post: GalleryPost, image: GalleryImage | None = None
    ) -> None:
        image = image or self._current_image()
        if image is None:
            return
        title = str(getattr(post, "title", "") or "").strip() or f"#{post.id}"
        if post.is_album:
            title += (
                f"  ·  {self._image_index + 1} / {len(post.images)}"
            )
        self.title_label.setText(title)
        self.title_label.setToolTip(title)
        self.site_label.setText(f"{self._site_name} · {post.site}")
        dimensions = (
            f"{image.width}×{image.height}"
            if image.width and image.height
            else "尺寸未知"
        )
        rating = RATING_TEXT.get((post.rating or "").lower(), "未知")
        score = f"分数 {post.score}" if post.score else "分数 —"
        self.meta_label.setText(f"{dimensions}   ·   {rating}   ·   {score}")
        if hasattr(self, "download_btn"):
            def spec(width: int, height: int, size: int, ext: str = "") -> str:
                parts: list[str] = []
                if width > 0 and height > 0:
                    parts.append(f"{width}×{height}")
                if size > 0:
                    parts.append(f"[{format_size(size)}]")
                if ext:
                    parts.append(ext.upper())
                return ("  " + " ".join(parts)) if parts else ""

            self.download_btn.setText(
                "下载原文件"
                + spec(
                    image.width,
                    image.height,
                    image.file_size or post.file_size,
                    image.file_ext,
                )
            )
        self.setWindowTitle(f"{title} · {self._site_name}")

        while self.tags_flow.count():
            item = self.tags_flow.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        tags = post.tags[:60]
        if not tags:
            self.tags_flow.addWidget(label("暂无标签", "dim"))
        for tag in tags:
            kind = post.tag_types.get(tag, "general")
            color = {
                "artist": "#C98A1E",
                "copyright": "#8E6BB8",
                "character": "#4F9A73",
                "general": "#8C6B5A",
                "meta": "#A28571",
            }.get(kind, "#8C6B5A")
            from ..gallery.tags_cn import display_tag

            full = display_tag(tag)
            display = display_tag(tag, max_len=36)
            button = QPushButton(display)
            button.setProperty("class", "tag")
            button.setCursor(Qt.PointingHandCursor)
            button.setMaximumWidth(264)
            button.setToolTip(full)
            button.setStyleSheet(
                f"QPushButton {{ background: #FDF5EF;"
                f" border: 1px solid #F5EBE4; color: {color};"
                " border-radius: 7px; padding: 3px 8px; font-size: 11px; }"
                "QPushButton:hover { background: #FFF3EA;"
                " border-color: #E8843C; }"
            )
            button.clicked.connect(lambda _checked=False, t=tag: self._tag_clicked(t))
            self.tags_flow.addWidget(button)
        self._relayout_tags()

    def _tag_clicked(self, tag: str) -> None:
        self.tag_search_requested.emit(tag)
        self.accept()

    def _download_current(self, variant: str = "file") -> None:
        post = self._display_post() or self._current()
        if post is None:
            return
        label = {"thumb": "缩略图", "sample": "大图", "file": "原文件"}.get(
            variant, "原文件"
        )
        try:
            jobs, skipped = self.ctx.gallery.downloads.enqueue(
                post.site, [post], variant
            )
        except Exception as exc:
            self._set_status(f"加入下载失败：{exc}", error=True)
            return
        if jobs:
            self._set_status(f"已加入{label}下载：{jobs[0].target.name}")
        elif skipped:
            self._set_status(f"{label}文件已存在，已跳过")
        else:
            self._set_status("已在下载队列中")

    # ------------------------------------------------------------------
    def _sr_options(self, post: GalleryPost | None = None) -> UpscaleOptions:
        settings = self.ctx.settings
        model = str(settings.get("gallery_sr_model", "realesrgan_x4plus_anime_6B"))
        spec = MODEL_SPECS.get(model)
        if spec is None:
            model = "realesrgan_x4plus_anime_6B"
            spec = MODEL_SPECS[model]
        try:
            scale = int(settings.get("gallery_sr_scale", 2) or 2)
        except Exception:
            scale = 2
        if scale not in spec.scales:
            scale = max(spec.scales)
        # Keep VRAM under control for very large works: 40M output pixels max.
        if post is not None and post.width > 0 and post.height > 0:
            while scale > 2 and post.width * post.height * scale * scale > 40_000_000:
                scale = 2
        tile = 0
        if post is not None and post.width > 0 and post.height > 0:
            if post.width * post.height * scale * scale > 20_000_000:
                tile = 256
        return UpscaleOptions(
            model=model, scale=scale, tile=tile, tta=False, output_format="jpg"
        )

    @staticmethod
    def _sr_target(post: GalleryPost, options: UpscaleOptions) -> Path:
        return (
            GALLERY_UPSCALE_DIR
            / post.site
            / str(post.id)
            / f"{options.cache_key}.jpg"
        )

    def _on_sr_toggled(self, checked: bool) -> None:
        if not checked:
            self._sr_retries = 0
            self._sr_post = None
            if self._original is not None:
                self.canvas.set_image(self._original)
                self._set_status(
                    f"原图 · {self._original.width()}×{self._original.height()}"
                )
            return
        if self._original is None:
            self._uncheck_sr()
            return
        if self._source_is_sample:
            self._set_status("当前只有预览图，无法超分", error=True)
            self._uncheck_sr()
            return
        post = self._display_post()
        if post is None:
            self._uncheck_sr()
            return
        options = self._sr_options(post)
        if not self._upscale.available(options):
            self._set_status("超分模型不可用（需要支持 Vulkan 的显卡）", error=True)
            self._uncheck_sr()
            return
        target = self._sr_target(post, options)
        request_id = f"{post.site}:{post.id}:{options.cache_key}"
        self._sr_request_id = request_id
        self._sr_post = post
        source = self._save_source(post)
        if source is None:
            self._set_status("无法准备超分源文件，请重新加载原图", error=True)
            self._uncheck_sr()
            return
        self._set_status(f"正在超分（{options.spec.label} · {options.scale}×）…", busy=True)
        try:
            # request_file validates an existing cache and re-runs if it is
            # corrupt, so a stale/partial result cannot permanently block SR.
            self._upscale.request_file(request_id, source, target, options)
        except Exception as exc:
            self._set_status(f"超分启动失败：{exc}", error=True)
            self._uncheck_sr()

    def _save_source(self, post: GalleryPost) -> Path | None:
        if len(self._source_bytes) < 32:
            return None
        try:
            GALLERY_TMP_DIR.mkdir(parents=True, exist_ok=True)
            ext = (post.file_ext or "jpg").lower()
            if ext not in ("jpg", "jpeg", "png", "webp"):
                ext = "jpg"
            path = GALLERY_TMP_DIR / f"{post.site}_{post.id}.{ext}"
            needs_write = (
                not path.exists()
                or path.stat().st_size != len(self._source_bytes)
            )
            if not needs_write:
                reader = QImageReader(str(path))
                needs_write = not reader.size().isValid()
            if needs_write:
                path.write_bytes(self._source_bytes)
            if not path.exists() or path.stat().st_size < 32:
                return None
            return path
        except Exception:
            return None

    def _load_sr_file(self, request_id: str, path: str) -> None:
        self._set_status("正在载入超分结果…", busy=True)
        run_async(
            _read_image,
            path,
            on_result=lambda image: self._apply_sr(request_id, image),
            on_error=lambda message: self._sr_failed(request_id, message),
            pool=self.ctx.gallery.pool,
        )

    def _apply_sr(self, request_id: str, image: QImage) -> None:
        if request_id != self._sr_request_id or not self.sr_btn.isChecked():
            return
        if image.isNull():
            self._sr_failed(request_id, "超分结果无法解码（缓存可能已损坏）")
            return
        pixmap = QPixmap.fromImage(image)
        self._sr_pixmap = pixmap
        self._sr_retries = 0
        self.canvas.set_image(pixmap)
        options = self._sr_options(self._sr_post or self._display_post())
        self._set_status(
            f"超分 {options.scale}× · {pixmap.width()}×{pixmap.height()}", busy=False
        )

    def _sr_failed(self, request_id: str, message: str) -> None:
        if request_id != self._sr_request_id:
            return
        post = self._sr_post or self._display_post()
        if post is not None:
            options = self._sr_options(post)
            target = self._sr_target(post, options)
            try:
                if target.exists():
                    target.unlink()
            except Exception:
                pass
        if (
            self.sr_btn.isChecked()
            and self._sr_retries < 1
            and bool(self._source_bytes)
        ):
            self._sr_retries += 1
            self._set_status(
                f"超分失败，正在自动重试（1/1）：{message}", busy=True
            )
            QTimer.singleShot(900, self._retry_sr)
            return
        self._set_status(f"超分失败，已回退原图：{message}", error=True)
        self._uncheck_sr()
        if self._original is not None:
            self.canvas.set_image(self._original)

    def _retry_sr(self) -> None:
        if not self.sr_btn.isChecked() or self._original is None:
            return
        if self._source_is_sample:
            self._uncheck_sr()
            return
        self._on_sr_toggled(True)

    def _on_sr_ready(self, request_id: str, path: str) -> None:
        if request_id != self._sr_request_id or not self.sr_btn.isChecked():
            return
        self._load_sr_file(request_id, path)

    def _on_sr_failed(self, request_id: str, message: str) -> None:
        self._sr_failed(request_id, message)

    def _uncheck_sr(self) -> None:
        self.sr_btn.blockSignals(True)
        self.sr_btn.setChecked(False)
        self.sr_btn.blockSignals(False)

    # ------------------------------------------------------------------
    def _set_status(self, message: str, *, busy: bool = False, error: bool = False) -> None:
        self.status_label.setText(message)
        self.status_label.setStyleSheet(
            "color: #FF8A97; font-size: 12px;"
            if error
            else "color: #8C93AA; font-size: 12px;"
        )
        if busy:
            self.spinner.start()
        else:
            self.spinner.stop()

    def _open_site(self) -> None:
        post = self._current()
        if post is None:
            return
        url = post.page_url or self.ctx.gallery.adapter(post.site).base_url
        QDesktopServices.openUrl(QUrl(url))

    def _verify_site(self) -> None:
        post = self._current()
        if post is None:
            return
        try:
            accepted = self.ctx.gallery.open_verification(
                post.site, self, f"{self.ctx.gallery.adapter(post.site).base_url}/"
            )
        except Exception as exc:
            self._set_status(f"打开验证窗口失败：{exc}", error=True)
            return
        if accepted:
            self._verify_sites.add(post.site)
            self._load(self._index, self._image_index)

    def _copy_link(self) -> None:
        post = self._display_post() or self._current()
        if post is None:
            return
        url = post.file_url or post.sample_url or post.page_url
        QGuiApplication.clipboard().setText(url)
        self._set_status("已复制链接")

    def _handle_escape(self) -> None:
        if self._fullscreen or self.isFullScreen():
            self._exit_fullscreen()
        else:
            self.reject()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Escape:
            # Fallback for platforms where the Esc QShortcut is consumed by
            # a focused child.  Esc first leaves fullscreen; a second Esc
            # closes the viewer.
            self._handle_escape()
            event.accept()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event) -> None:
        self._token += 1
        self._closing = True
        self._sr_request_id = ""
        self._stop_video()
        self._clear_album_strip()
        self._cache.clear()
        self._details.clear()
        self._original = None
        self._sr_pixmap = None
        self._fullscreen = False
        self.canvas.clear_image()
        super().closeEvent(event)
