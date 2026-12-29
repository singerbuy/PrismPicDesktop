"""Widgets for the Gynodiversity / 多样性 gallery module.

The site represents one contributor as a group of up to three view shots and
its viewer lets those shots be compared side by side.  The stock gallery
viewer only handles a single image (or an album strip), so this module ships a
small dedicated tile and viewer while reusing the gallery HTTP/cache stack.
"""
from __future__ import annotations

import logging
from typing import Iterable

from PySide6.QtCore import QRectF, Qt, Signal, QUrl
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QImage,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..gallery.adapters.gynodiversity import (
    BASE,
    VIEW_CODES,
    VIEW_LABELS_CN,
    VIEW_NAMES,
)
from ..gallery.http import url_host
from ..theme import icon
from ..workers import run_async
from .base import Spinner, icon_button, label

log = logging.getLogger(__name__)
VIEW_ORDER = {code: index for index, code in enumerate(VIEW_CODES)}
SITE_ID = "gynodiversity"


def _decode(data: bytes) -> QImage:
    image = QImage.fromData(data)
    if not image.isNull():
        return image
    try:
        from io import BytesIO

        from PIL import Image

        with Image.open(BytesIO(data)) as source:
            rgba = source.convert("RGBA")
            width, height = rgba.size
            return QImage(
                rgba.tobytes("raw", "RGBA"),
                width,
                height,
                QImage.Format.Format_RGBA8888,
            ).copy()
    except Exception:
        return QImage()


def _view_label(shot, shots: Iterable) -> str:
    code = str(getattr(shot, "view", "") or "").upper()
    base = VIEW_LABELS_CN.get(code, "照片")
    same = [item for item in shots if str(item.view).upper() == code]
    if len(same) > 1:
        for offset, item in enumerate(same):
            if getattr(item, "key", "") == getattr(shot, "key", ""):
                return f"{base} {offset + 1}"
    return base


def _view_tooltip(code: str) -> str:
    code = str(code or "").upper()
    name = VIEW_NAMES.get(code, "")
    return f"{VIEW_LABELS_CN.get(code, '照片')} · {name}" if name else ""


def _tool_button(text: str) -> QPushButton:
    button = QPushButton(text)
    button.setCheckable(True)
    button.setCursor(Qt.PointingHandCursor)
    button.setMinimumHeight(38)
    button.setStyleSheet(
        "QPushButton { background: #FFFFFF; color: #3A261D;"
        " border: 1px solid #F0E2D8; border-radius: 8px;"
        " padding: 0 18px; font-weight: 600; }"
        "QPushButton:hover { border-color: #E8843C; color: #CC7435; }"
        "QPushButton:checked { background: #E8843C; color: #FFFFFF;"
        " border-color: #E8843C; }"
    )
    return button


class DiversityTile(QWidget):
    """A square, cover-cropped thumbnail tile."""

    clicked = Signal(object)

    def __init__(
        self,
        post,
        loader,
        *,
        referer: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.post = post
        self._loader = loader
        self._referer = referer
        self._pixmap: QPixmap | None = None
        self._requested_bucket = 0
        self._hover = False
        self._placeholder = icon("image", "#C9B2A3", 28).pixmap(28, 28)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(168, 168)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.setAttribute(Qt.WA_Hover, True)
        self.setToolTip(self._tooltip())
        self._request_thumb()

    def _tooltip(self) -> str:
        post = self.post
        contributor = str(getattr(post, "source", "") or "")
        if not contributor:
            contributor = str(getattr(post, "id", "") or "").split("_", 1)[0]
        views: list[str] = []
        for image in getattr(post, "images", ()) or ():
            code = str(getattr(image, "view", "") or "").upper()
            text = VIEW_LABELS_CN.get(code, "")
            if text and text not in views:
                views.append(text)
        suffix = " · " + " / ".join(views) if views else ""
        return f"投稿者 {contributor}{suffix}" if contributor else "查看照片"

    def _request_thumb(self) -> None:
        url = str(getattr(self.post, "preview_url", "") or "")
        if not url:
            return
        bucket = max(
            240, min(1800, int(self.width() * self.devicePixelRatioF() * 1.08))
        )
        if bucket <= self._requested_bucket:
            return
        self._requested_bucket = bucket
        try:
            self._loader.request(
                SITE_ID,
                url,
                referer=self._referer,
                bucket=bucket,
                callback=self._on_thumb,
            )
        except Exception:
            log.debug("diversity thumbnail request failed", exc_info=True)

    def _on_thumb(self, pixmap: QPixmap | None) -> None:
        if pixmap is None or pixmap.isNull():
            return
        self._pixmap = pixmap
        self.update()

    def set_tile_size(self, width: int) -> None:
        width = max(80, int(width))
        if width == self.width() and width == self.height():
            return
        self.setFixedSize(width, width)
        self.updateGeometry()
        # A larger grid cell needs a sharper thumbnail to stay crisp.
        self._request_thumb()

    def prepare_card_width(self, width: int) -> None:
        self.set_tile_size(width)

    def height_for_width(self, width: int) -> int:
        return max(80, int(width))

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, 10, 10)
        painter.setClipPath(path)
        painter.fillRect(self.rect(), QColor("#FFF3EA"))
        pixmap = self._pixmap
        if pixmap is not None and not pixmap.isNull():
            scaled = pixmap.scaled(
                self.size(),
                Qt.KeepAspectRatioByExpanding,
                Qt.SmoothTransformation,
            )
            x = (scaled.width() - self.width()) // 2
            y = (scaled.height() - self.height()) // 2
            painter.drawPixmap(0, 0, scaled, x, y, self.width(), self.height())
        else:
            painter.drawPixmap(
                (self.width() - self._placeholder.width()) // 2,
                (self.height() - self._placeholder.height()) // 2,
                self._placeholder,
            )
        if self._hover:
            painter.fillRect(rect, QColor(232, 132, 60, 22))
        painter.setClipping(False)
        painter.setPen(QPen(QColor(232, 132, 60, 110), 1))
        painter.drawPath(path)

    def enterEvent(self, event) -> None:
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self.clicked.emit(self.post)
        super().mouseReleaseEvent(event)


class ScaledImageLabel(QLabel):
    """A QLabel that keeps an aspect-fitted source pixmap while resizing."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._source: QPixmap | None = None
        self.setAlignment(Qt.AlignCenter)
        # Ignore the pixmap's natural size so multi-frame layouts always give
        # every frame an equal share of the available width.
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.setMinimumSize(1, 1)
        self.setStyleSheet("background: transparent; color: #8C6B5A;")

    def set_message(self, text: str) -> None:
        self._source = None
        self.setPixmap(QPixmap())
        self.setText(text)

    def set_source(self, pixmap: QPixmap | None) -> None:
        self._source = pixmap
        self.setText("")
        self._rescale()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._rescale()

    def _rescale(self) -> None:
        if self._source is None or self._source.isNull():
            return
        size = self.size()
        if size.width() <= 0 or size.height() <= 0:
            return
        self.setPixmap(
            self._source.scaled(
                size,
                Qt.KeepAspectRatio,
                Qt.SmoothTransformation,
            )
        )


class DiversityImageFrame(QFrame):
    def __init__(self, shot, caption: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.shot = shot
        self.shot_key = str(getattr(shot, "key", "") or "")
        self.setObjectName("DiversityFrame")
        self.setStyleSheet(
            "QFrame#DiversityFrame { background: #FFFAF6;"
            " border: 1px solid #F0E2D8; border-radius: 10px; }"
        )
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.image_label = ScaledImageLabel(self)
        self.image_label.set_message("正在加载…")
        layout.addWidget(self.image_label, 1)
        self.caption = label(caption, "muted")
        self.caption.setAlignment(Qt.AlignCenter)
        self.caption.setFixedHeight(28)
        self.caption.setStyleSheet(
            "color: #8C6B5A; font-size: 12px; background: #FFFDFB;"
            " border-top: 1px solid #F0E2D8;"
            " border-bottom-left-radius: 10px; border-bottom-right-radius: 10px;"
        )
        layout.addWidget(self.caption)

    def set_image(self, pixmap: QPixmap | None) -> None:
        self.image_label.set_source(pixmap)

    def set_error(self, message: str) -> None:
        self.image_label.set_message(message or "加载失败")


class DiversityViewerDialog(QDialog):
    """Viewer for one contributor's related view shots."""

    def __init__(
        self,
        ctx,
        posts: list,
        index: int,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._posts = list(posts)
        self._index = max(0, min(index, max(0, len(self._posts) - 1)))
        self._primary_key = ""
        self._secondary_key = ""
        self._layout = "single"
        self._frames_by_key: dict[str, DiversityImageFrame] = {}
        self._pixmaps: dict[str, QPixmap] = {}
        self._errors: dict[str, str] = {}
        self._inflight: set[str] = set()
        self._view_buttons: dict[str, QPushButton] = {}
        self._layout_buttons: dict[str, QPushButton] = {}
        self._closed = False
        self._syncing = False

        self.setWindowTitle("多样性 · 照片查看器")
        self.setModal(True)
        self.resize(1320, 880)
        self.setMinimumSize(980, 680)
        self._build()
        self.finished.connect(lambda _result: setattr(self, "_closed", True))
        if self._posts:
            self._show_index(self._index)

    # ------------------------------------------------------------------
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        bar = QFrame()
        bar.setStyleSheet(
            "QFrame { background: #FFFFFF;"
            " border-bottom: 1px solid #F0E2D8; }"
        )
        bar.setFixedHeight(58)
        top = QHBoxLayout(bar)
        top.setContentsMargins(14, 8, 14, 8)
        top.setSpacing(8)
        self.prev_btn = icon_button("back", "上一张（←）", size=15, button_size=32)
        self.prev_btn.clicked.connect(lambda: self._step(-1))
        self.next_btn = icon_button(
            "chevron_right", "下一张（→）", size=15, button_size=32
        )
        self.next_btn.clicked.connect(lambda: self._step(1))
        self.position_label = label("0 / 0", "muted")
        self.position_label.setMinimumWidth(78)
        self.position_label.setAlignment(Qt.AlignCenter)
        top.addWidget(self.prev_btn)
        top.addWidget(self.position_label)
        top.addWidget(self.next_btn)
        top.addSpacing(12)
        self.contributor_label = label("", "dim")
        top.addWidget(self.contributor_label)
        self.image_status = label("图片被拦截 · 点右上角盾牌验证", "dim")
        self.image_status.setStyleSheet("color: #CC7435; font-size: 11px;")
        self.image_status.hide()
        top.addWidget(self.image_status)
        top.addStretch(1)
        self.spinner = Spinner(17)
        self.spinner.hide()
        top.addWidget(self.spinner)
        self.verify_btn = icon_button(
            "shield", "打开站点验证", size=15, button_size=32
        )
        self.verify_btn.clicked.connect(self._verify_site)
        self.open_btn = icon_button(
            "external", "在原站查看投稿者", size=15, button_size=32
        )
        self.open_btn.clicked.connect(self._open_site)
        self.close_btn = icon_button("close", "关闭（Esc）", size=15, button_size=32)
        self.close_btn.clicked.connect(self.reject)
        top.addWidget(self.verify_btn)
        top.addWidget(self.open_btn)
        top.addWidget(self.close_btn)
        root.addWidget(bar)

        self.frames_host = QWidget()
        self.frames_host.setStyleSheet("background: #FFFAF6;")
        self.frames_layout = QHBoxLayout(self.frames_host)
        self.frames_layout.setContentsMargins(14, 14, 14, 14)
        self.frames_layout.setSpacing(10)
        root.addWidget(self.frames_host, 1)

        tools = QFrame()
        tools.setStyleSheet(
            "QFrame { background: #FFFFFF;"
            " border-top: 1px solid #F0E2D8; }"
        )
        tools_layout = QVBoxLayout(tools)
        tools_layout.setContentsMargins(14, 10, 14, 12)
        tools_layout.setSpacing(8)

        self.view_row = QWidget()
        view_layout = QHBoxLayout(self.view_row)
        view_layout.setContentsMargins(0, 0, 0, 0)
        view_layout.setSpacing(8)
        view_layout.addStretch(1)
        self.view_label = label("投稿者大类", "dim")
        view_layout.addWidget(self.view_label)
        tools_layout.addWidget(self.view_row)

        self.layout_row = QWidget()
        layout_row = QHBoxLayout(self.layout_row)
        layout_row.setContentsMargins(0, 0, 0, 0)
        layout_row.setSpacing(8)
        layout_row.addStretch(1)
        for text, key in (
            ("单个", "single"),
            ("双联画", "diptych"),
            ("三联画", "triptych"),
        ):
            button = _tool_button(text)
            button.setToolTip(
                {
                    "single": "只看当前大类",
                    "diptych": "并排对比另一个大类",
                    "triptych": "并排对比另外两个大类",
                }[key]
            )
            button.clicked.connect(lambda _c=False, k=key: self._choose_layout(k))
            self._layout_buttons[key] = button
            layout_row.addWidget(button)
        layout_row.addStretch(1)
        tools_layout.addWidget(self.layout_row)

        self.compare_row = QWidget()
        compare_layout = QHBoxLayout(self.compare_row)
        compare_layout.setContentsMargins(0, 0, 0, 0)
        compare_layout.setSpacing(8)
        compare_layout.addStretch(1)
        compare_layout.addWidget(label("对比", "dim"))
        self.compare_combo = QComboBox()
        self.compare_combo.setMinimumWidth(150)
        self.compare_combo.currentIndexChanged.connect(self._on_compare_changed)
        compare_layout.addWidget(self.compare_combo)
        compare_layout.addStretch(1)
        tools_layout.addWidget(self.compare_row)
        self.compare_row.hide()
        root.addWidget(tools)

    # ------------------------------------------------------------------
    def _current_post(self):
        if 0 <= self._index < len(self._posts):
            return self._posts[self._index]
        return None

    def _shots(self, post) -> tuple:
        return tuple(getattr(post, "images", ()) or ())

    def _find_primary(self, post):
        shots = self._shots(post)
        if not shots:
            return None
        wanted = str(getattr(post, "id", "") or "")
        for shot in shots:
            if getattr(shot, "key", "") == wanted:
                return shot
        wanted_url = str(getattr(post, "file_url", "") or "")
        for shot in shots:
            if wanted_url and getattr(shot, "file_url", "") == wanted_url:
                return shot
        return shots[0]

    def _show_index(self, index: int) -> None:
        if not self._posts:
            return
        self.image_status.hide()
        self._index = max(0, min(index, len(self._posts) - 1))
        post = self._current_post()
        primary = self._find_primary(post)
        self._primary_key = str(getattr(primary, "key", "") or "") if primary else ""
        self._secondary_key = ""
        self._layout = "single"
        self._rebuild_view_buttons(post)
        self._update_position()
        self._update_controls()
        self._render()

    def _update_position(self) -> None:
        self.position_label.setText(f"{self._index + 1} / {len(self._posts)}")
        self.prev_btn.setEnabled(self._index > 0)
        self.next_btn.setEnabled(self._index < len(self._posts) - 1)
        post = self._current_post()
        contributor = str(getattr(post, "source", "") or "") if post else ""
        if not contributor and post is not None:
            contributor = str(getattr(post, "id", "") or "").split("_", 1)[0]
        self.contributor_label.setText(f"投稿者 {contributor}" if contributor else "")

    def _clear_layout(self, layout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

    def _rebuild_view_buttons(self, post) -> None:
        while self.view_row.layout().count() > 2:
            item = self.view_row.layout().takeAt(2)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self._view_buttons.clear()
        shots = self._shots(post)
        if not shots:
            return
        layout = self.view_row.layout()
        for shot in shots:
            code = str(getattr(shot, "view", "") or "").upper()
            button = _tool_button(_view_label(shot, shots))
            button.setToolTip(_view_tooltip(code))
            button.setChecked(str(getattr(shot, "key", "")) == self._primary_key)
            button.clicked.connect(
                lambda _c=False, s=shot: self._choose_primary(s)
            )
            layout.addWidget(button)
            self._view_buttons[str(getattr(shot, "key", ""))] = button
        layout.addStretch(1)

    def _primary_shot(self):
        post = self._current_post()
        if post is None:
            return None
        shots = self._shots(post)
        for shot in shots:
            if getattr(shot, "key", "") == self._primary_key:
                return shot
        return self._find_primary(post)

    def _alternatives(self) -> list:
        post = self._current_post()
        if post is None:
            return []
        primary = self._primary_shot()
        if primary is None:
            return []
        return [
            shot
            for shot in self._shots(post)
            if getattr(shot, "view", "") != getattr(primary, "view", "")
        ]

    def _update_controls(self) -> None:
        post = self._current_post()
        shots = self._shots(post)
        alternatives = self._alternatives()
        other_views: list[str] = []
        for shot in alternatives:
            code = str(getattr(shot, "view", "") or "").upper()
            if code not in other_views:
                other_views.append(code)
        self._layout_buttons["single"].setChecked(self._layout == "single")
        self._layout_buttons["diptych"].setVisible(bool(alternatives))
        self._layout_buttons["triptych"].setVisible(len(other_views) >= 2)
        self.layout_row.setVisible(bool(alternatives))
        self.layout_row.setEnabled(bool(alternatives))
        if self._layout == "diptych" and not alternatives:
            self._layout = "single"
        if self._layout == "triptych" and len(other_views) < 2:
            self._layout = "single"
        self._layout_buttons["diptych"].setChecked(self._layout == "diptych")
        self._layout_buttons["triptych"].setChecked(self._layout == "triptych")

        self.compare_row.setVisible(
            self._layout == "diptych" and len(alternatives) > 1
        )
        if self.compare_row.isVisible():
            self._syncing = True
            try:
                self.compare_combo.clear()
                for shot in alternatives:
                    self.compare_combo.addItem(
                        _view_label(shot, shots), str(getattr(shot, "key", ""))
                    )
                if self._secondary_key not in {
                    self.compare_combo.itemData(i)
                    for i in range(self.compare_combo.count())
                }:
                    self._secondary_key = (
                        str(self.compare_combo.itemData(0))
                        if self.compare_combo.count()
                        else ""
                    )
                index = self.compare_combo.findData(self._secondary_key)
                self.compare_combo.setCurrentIndex(max(0, index))
            finally:
                self._syncing = False
        for key, button in self._view_buttons.items():
            button.setChecked(key == self._primary_key)

    def _choose_primary(self, shot) -> None:
        key = str(getattr(shot, "key", "") or "")
        if not key or key == self._primary_key:
            self._update_controls()
            return
        self._primary_key = key
        self._secondary_key = ""
        self._update_controls()
        self._render()

    def _choose_layout(self, layout: str) -> None:
        if layout not in ("single", "diptych", "triptych"):
            return
        if self._layout == layout:
            self._update_controls()
            return
        alternatives = self._alternatives()
        if layout in ("diptych", "triptych") and not alternatives:
            return
        if layout == "triptych":
            views = {
                str(getattr(shot, "view", "") or "").upper()
                for shot in alternatives
            }
            if len(views) < 2:
                return
        self._layout = layout
        self._update_controls()
        self._render()

    def _on_compare_changed(self, index: int) -> None:
        if self._syncing:
            return
        data = self.compare_combo.itemData(index)
        if data is None:
            return
        self._secondary_key = str(data)
        if self._layout == "diptych":
            self._render()

    def _visible_shots(self) -> list:
        primary = self._primary_shot()
        if primary is None:
            return []
        shots = self._shots(self._current_post())
        if self._layout not in ("diptych", "triptych"):
            return [primary]
        alternatives = self._alternatives()
        if self._layout == "diptych":
            secondary = None
            for shot in alternatives:
                if getattr(shot, "key", "") == self._secondary_key:
                    secondary = shot
                    break
            if secondary is None and alternatives:
                secondary = alternatives[0]
                self._secondary_key = str(getattr(secondary, "key", ""))
            return [primary, secondary] if secondary is not None else [primary]
        others: dict[str, object] = {}
        for shot in alternatives:
            code = str(getattr(shot, "view", "") or "").upper()
            if code and code not in others:
                others[code] = shot
        ordered = [
            others[code]
            for code in sorted(others, key=lambda item: VIEW_ORDER.get(item, 99))
        ]
        return [primary, *ordered[:2]]

    def _render(self) -> None:
        self._clear_frames()
        post = self._current_post()
        if post is None:
            return
        for shot in self._visible_shots():
            caption = _view_label(shot, self._shots(post))
            frame = DiversityImageFrame(shot, caption, self.frames_host)
            key = str(getattr(shot, "key", "") or "")
            self.frames_layout.addWidget(frame, 1)
            self._frames_by_key[key] = frame
            self._ensure_image(shot)
        if not any(key in self._errors for key in self._frames_by_key):
            self.image_status.hide()
        self._update_controls()

    def _clear_frames(self) -> None:
        self._frames_by_key.clear()
        self._clear_layout(self.frames_layout)

    # -- image loading --------------------------------------------------
    def _ensure_image(self, shot) -> None:
        key = str(getattr(shot, "key", "") or "")
        if not key:
            return
        frame = self._frames_by_key.get(key)
        if key in self._pixmaps:
            if frame is not None:
                frame.set_image(self._pixmaps[key])
            return
        if key in self._errors:
            if frame is not None:
                frame.set_error(self._errors[key])
            return
        if key in self._inflight:
            return
        self._inflight.add(key)
        self._update_spinner()
        run_async(
            self._fetch_image,
            shot,
            on_result=lambda result: self._on_image_loaded(result),
            on_error=lambda message, k=key: self._on_image_failed(k, message),
            pool=getattr(self.ctx.gallery, "pool", None),
        )

    def _fetch_image(self, shot) -> tuple[str, QImage]:
        gallery = self.ctx.gallery
        url = str(getattr(shot, "file_url", "") or "")
        key = str(getattr(shot, "key", "") or "")
        if not url:
            raise RuntimeError("该照片没有可用的图片地址")
        data = None
        try:
            cache = gallery.media_cache
            data = cache.get(SITE_ID, url, "webp")
        except Exception:
            data = None
        if data is None:
            data = gallery.http.get_bytes(
                SITE_ID,
                url,
                referer=f"{BASE}/gallery",
                timeout=(8.0, 30.0),
                retries=2,
                limiter_key=f"img:{url_host(url)}",
                limiter_interval=0.02,
                host_limit=8,
            )
            try:
                gallery.media_cache.put(SITE_ID, url, "webp", data)
            except Exception:
                pass
        return key, _decode(data)

    def _on_image_loaded(self, payload) -> None:
        if self._closed:
            return
        key, image = payload
        self._inflight.discard(key)
        if image is None or image.isNull():
            self._on_image_failed(key, "图片解码失败")
            return
        pixmap = QPixmap.fromImage(image)
        self._pixmaps[key] = pixmap
        self._errors.pop(key, None)
        frame = self._frames_by_key.get(key)
        if frame is not None:
            try:
                frame.set_image(pixmap)
            except RuntimeError:
                pass
        if not self._inflight and not any(
            key in self._errors for key in self._frames_by_key
        ):
            self.image_status.hide()
        self._update_spinner()

    def _on_image_failed(self, key: str, message: str) -> None:
        if self._closed:
            return
        self._inflight.discard(key)
        self._errors[key] = message or "加载失败"
        frame = self._frames_by_key.get(key)
        if frame is not None:
            try:
                frame.set_error(self._errors[key])
            except RuntimeError:
                pass
        lowered = message.lower()
        if "403" in lowered or "验证" in lowered or "challenge" in lowered:
            self.image_status.show()
        self._update_spinner()

    def _update_spinner(self) -> None:
        if self._inflight:
            self.spinner.start()
            self.spinner.show()
        else:
            self.spinner.stop()
            self.spinner.hide()

    # -- navigation / actions ------------------------------------------
    def _step(self, delta: int) -> None:
        target = self._index + delta
        if not (0 <= target < len(self._posts)):
            return
        self._show_index(target)

    def _verify_site(self) -> None:
        if not self._posts:
            return
        start_url = f"{BASE}/gallery"
        try:
            accepted = self.ctx.gallery.open_verification(
                SITE_ID, self, start_url
            )
        except Exception as exc:
            self._set_status(f"打开验证失败：{exc}")
            return
        if accepted:
            self._errors.clear()
            self._pixmaps.clear()
            self.image_status.hide()
            for post in self._posts:
                for image in getattr(post, "images", ()) or ():
                    self._pixmaps.pop(str(getattr(image, "key", "") or ""), None)
            self._render()

    def _set_status(self, text: str) -> None:
        self.contributor_label.setText(text)

    def _open_site(self) -> None:
        post = self._current_post()
        if post is None:
            return
        url = str(getattr(post, "page_url", "") or f"{BASE}/gallery")
        QDesktopServices.openUrl(QUrl(url))

    def keyPressEvent(self, event) -> None:
        if event.matches(QKeySequence.StandardKey.Close) or event.key() == Qt.Key_Escape:
            self.reject()
            return
        if event.key() == Qt.Key_Left:
            self._step(-1)
            event.accept()
            return
        if event.key() == Qt.Key_Right:
            self._step(1)
            event.accept()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event) -> None:
        self._closed = True
        super().closeEvent(event)
