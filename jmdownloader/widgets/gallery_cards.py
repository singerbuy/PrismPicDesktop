"""Waterfall cards for the multi-site gallery."""
from __future__ import annotations

import hashlib

from PySide6.QtCore import QRect, QRectF, Qt, Signal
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
from PySide6.QtWidgets import QMenu, QWidget

from ..gallery.models import GalleryPost
from ..gallery.tags_cn import TagTranslationStore
from ..gallery.thumbs import MAX_EDGE, MIN_EDGE, UPGRADE_FACTOR, ThumbnailLoader

FOOTER_HEIGHT = 32
RADIUS = 13
CHECK_SIZE = 24


class GalleryCard(QWidget):
    opened = Signal(object)
    action_requested = Signal(object, str)
    selection_changed = Signal()
    geometry_changed = Signal()

    def __init__(
        self,
        post: GalleryPost,
        loader: ThumbnailLoader,
        *,
        site_name: str = "",
        referer: str = "",
        show_meta: bool = True,
        show_badges: bool = True,
        selectable: bool = False,
        allow_original: bool = True,
        tags_cn: TagTranslationStore | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.post = post
        self._loader = loader
        self._site_name = site_name or post.site
        self._referer = referer
        self._tags_cn = tags_cn
        self._show_meta = show_meta
        self._show_badges = show_badges
        self._selectable = selectable
        self._selected = False
        self._hover = False
        self._video = (post.file_ext or "").lower() in {
            "mp4",
            "webm",
            "mov",
            "m4v",
        } or any(image.is_video for image in post.images)
        self._pixmap: QPixmap | None = None
        self._scaled: QPixmap | None = None
        self._scaled_key: tuple[int, int, int] | None = None
        self._scaled_source = QRectF()
        self._column_width = 240
        self._aspect = post.aspect
        self._thumb_requested = False
        self._thumb_url = ""
        self._thumb_edge = 0
        self._displayed_edge = 0
        self._high_res_requested = False
        self._allow_original = bool(allow_original)
        self._upgrade_failed = False
        self._upgrade_retries = 0
        self.setCursor(Qt.PointingHandCursor)
        self.setAttribute(Qt.WA_Hover, True)
        self.setMouseTracking(True)
        if show_badges:
            self.setToolTip(self._tooltip_text())
        self._apply_size()
        self._request_thumb()
    # -- sizing ----------------------------------------------------------
    def _apply_size(self) -> None:
        height = self._image_height() + (FOOTER_HEIGHT if self._show_meta else 0)
        # ``resize`` (not ``setFixedSize``) avoids updateGeometry() propagating
        # into the parent layout; the masonry layout assigns the real geometry
        # and the page only repositions this card's column.
        self.resize(max(80, self._column_width), max(60, height))

    def _image_height(self) -> int:
        return max(60, int(round(self._column_width / max(0.25, self._aspect))))

    def prepare_card_width(self, width: int) -> None:
        width = max(80, int(width))
        if width == self._column_width:
            return
        self._column_width = width
        self._scaled = None
        self._scaled_key = None
        self._apply_size()
        # On high-DPI screens 2-4 columns need a much larger source than the
        # initial 240 px default column width; upgrade only when necessary.
        self._maybe_upgrade_thumb()
        self.update()

    def height_for_width(self, width: int) -> int:
        image_height = max(60, int(round(max(80, int(width)) / max(0.25, self._aspect))))
        return image_height + (FOOTER_HEIGHT if self._show_meta else 0)

    # -- thumbnail -------------------------------------------------------
    def _device_pixel_ratio(self) -> float:
        try:
            return max(1.0, min(3.0, float(self.devicePixelRatioF())))
        except Exception:
            return 1.0

    def _target_bucket(self) -> int:
        """Longest device-pixel edge the painted image area needs.

        The card uses center-crop (KeepAspectRatioByExpanding), so a tall
        portrait post needs height-pixels rather than just column-width pixels.
        """
        ratio = self._device_pixel_ratio()
        needed = int(
            round(max(self._column_width, self._image_height()) * ratio * 1.08)
        )
        return max(MIN_EDGE, min(MAX_EDGE, needed))

    def _sample_thumb_url(self) -> str:
        return self.post.sample_url or self.post.preview_url or self.post.file_url

    def _original_thumb_url(self) -> str:
        if self._video or (self.post.file_ext or "").lower() in {
            "mp4", "webm", "mov", "m4v",
        }:
            return ""
        return self.post.file_url

    def _request_thumb(self, *, url: str | None = None, upgrade: bool = False) -> None:
        # Cards start with the (fast) sample image and upgrade when a larger
        # column width or high-DPI display demands more detail.  The loader
        # reuses the raw disk cache, so an upgrade rarely refetches the URL.
        bucket = self._target_bucket()
        chosen = url or self._sample_thumb_url()
        if not chosen or (self._thumb_requested and not upgrade):
            return
        if upgrade and chosen == self._thumb_url and bucket <= self._thumb_edge * UPGRADE_FACTOR:
            return
        self._thumb_requested = True
        self._thumb_url = chosen
        self._thumb_edge = max(self._thumb_edge, bucket)
        callback = lambda pixmap, request_url=chosen, request_bucket=bucket: (
            self._on_thumb(pixmap, request_url, request_bucket)
        )
        self._loader.request(
            self.post.site,
            chosen,
            referer=self._referer,
            bucket=bucket,
            callback=callback,
        )

    def _maybe_upgrade_thumb(self) -> None:
        if not self._thumb_requested:
            return
        target = self._target_bucket()
        # First re-decode the current URL at the larger device-pixel edge.  The
        # disk cache keeps raw response bytes, so this normally needs no new
        # network request and is enough when the sample itself is high-res
        # (yande / konachan / wallhaven).
        if target > self._thumb_edge * UPGRADE_FACTOR:
            self._request_thumb(url=self._thumb_url, upgrade=True)
            return
        # Only if the decoded source is still visibly smaller than the painted
        # area do we switch once to the full-size file for real detail
        # (danbooru / gelbooru samples are only ~850 px wide).
        if (
            self._allow_original
            and not self._high_res_requested
            and self._displayed_edge > 0
            and self._displayed_edge < target * 0.92
        ):
            original = self._original_thumb_url()
            if original and original != self._thumb_url:
                self._high_res_requested = True
                self._request_thumb(url=original, upgrade=True)

    def _on_thumb(
        self, pixmap: QPixmap | None, url: str = "", _bucket: int = 0
    ) -> None:
        if pixmap is None or pixmap.isNull():
            if not url or url == self._thumb_url:
                self._upgrade_failed = True
            return
        if url and url != self._thumb_url:
            return
        self._upgrade_failed = False
        edge = max(pixmap.width(), pixmap.height())
        if edge + 8 < self._displayed_edge:
            return
        self._pixmap = pixmap
        self._displayed_edge = edge
        self._scaled = None
        self._scaled_key = None
        if self.post.width <= 0 or self.post.height <= 0:
            self._set_aspect(pixmap.width() / max(1, pixmap.height()))
        # _maybe_upgrade_thumb() is idempotent and checks the largest requested
        # edge first, so even a late preview callback safely re-evaluates the
        # target after an aspect correction without a premature original fetch.
        self._maybe_upgrade_thumb()
        # Only this card repaints; the page never calls update() on the canvas.
        self.update()

    def _set_aspect(self, aspect: float) -> None:
        aspect = max(0.25, min(4.0, float(aspect or 0.75)))
        if abs(aspect - self._aspect) < 0.02:
            return
        self._aspect = aspect
        self._apply_size()
        # A taller corrected aspect raises the required decode edge; re-check
        # the thumbnail upgrade before the column-local relayout.
        self._maybe_upgrade_thumb()
        # Deliberately do NOT invalidate the whole masonry layout here: the
        # gallery page coalesces this into a column-local reposition so a
        # thumbnail finishing never reflows the entire page.
        self.geometry_changed.emit()

    # -- state -----------------------------------------------------------
    def set_selected(self, selected: bool) -> None:
        selected = bool(selected)
        if selected == self._selected:
            return
        self._selected = selected
        self.update()
        self.selection_changed.emit()

    def is_selected(self) -> bool:
        return self._selected

    def set_selectable(self, selectable: bool) -> None:
        self._selectable = bool(selectable)
        self.update()

    @property
    def allows_original(self) -> bool:
        return self._allow_original

    @property
    def upgrade_failed(self) -> bool:
        return self._upgrade_failed

    @property
    def can_retry_upgrade(self) -> bool:
        return self._upgrade_failed and self._upgrade_retries < 3

    def set_allow_original(self, enabled: bool) -> None:
        """Enable the full-size upgrade when the card is near the viewport."""
        if not enabled or self._allow_original:
            return
        self._allow_original = True
        self._maybe_upgrade_thumb()

    def retry_upgrade(self) -> None:
        """Retry a failed download so a slow-host timeout is not permanent."""
        if not self.can_retry_upgrade:
            return
        self._upgrade_retries += 1
        self._upgrade_failed = False
        self._high_res_requested = False
        self._thumb_edge = self._displayed_edge
        self._maybe_upgrade_thumb()

    # -- painting --------------------------------------------------------
    def _scaled_pixmap(self, target: QRect) -> tuple[QPixmap, QRectF] | None:
        """Return a device-pixel-scaled pixmap and its centered source rect.

        Painting at ``devicePixelRatio`` avoids a 2x/3x upscale of the pixmap
        by Qt on high-DPI screens, which was the main source of blur in 2-4
        column layouts.
        """
        if self._pixmap is None or self._pixmap.isNull():
            return None
        dpr = self._device_pixel_ratio()
        pw = max(1, int(round(target.width() * dpr)))
        ph = max(1, int(round(target.height() * dpr)))
        key = (pw, ph, self._pixmap.cacheKey())
        if self._scaled is not None and self._scaled_key == key:
            return self._scaled, self._scaled_source
        scaled = self._pixmap.scaled(
            pw,
            ph,
            Qt.KeepAspectRatioByExpanding,
            Qt.SmoothTransformation,
        )
        source = QRectF(
            max(0.0, (scaled.width() - pw) / 2.0),
            max(0.0, (scaled.height() - ph) / 2.0),
            min(scaled.width(), pw),
            min(scaled.height(), ph),
        )
        self._scaled = scaled
        self._scaled_key = key
        self._scaled_source = source
        return scaled, source

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHints(
            QPainter.Antialiasing | QPainter.SmoothPixmapTransform
        )
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, RADIUS, RADIUS)
        painter.setClipPath(path)

        # Card background.
        painter.fillRect(rect, QColor("#FFFFFF"))

        image_height = self._image_height()
        image_rect = QRect(0, 0, self.width(), image_height)
        if not self._paint_image(painter, image_rect):
            self._paint_placeholder(painter, image_rect)

        if self._show_meta:
            self._paint_footer(painter, QRect(0, image_height, self.width(), FOOTER_HEIGHT))

        if self._show_badges:
            self._paint_rating(painter, image_rect)
            if self._video:
                self._paint_video_badge(painter, image_rect)

        if self._selectable:
            self._paint_check(painter)

        if self._hover:
            painter.fillPath(path, QColor(232, 132, 60, 12))
            painter.setPen(QPen(QColor(232, 132, 60, 170), 1.2))
            painter.setBrush(Qt.NoBrush)
            painter.drawPath(path)
        elif self._selected:
            painter.setPen(QPen(QColor(232, 132, 60, 235), 2.0))
            painter.setBrush(Qt.NoBrush)
            painter.drawPath(path)
        else:
            painter.setPen(QPen(QColor(58, 38, 29, 18), 1.0))
            painter.setBrush(Qt.NoBrush)
            painter.drawPath(path)
        painter.end()

    def _paint_image(self, painter: QPainter, rect: QRect) -> bool:
        prepared = self._scaled_pixmap(rect)
        if prepared is None:
            return False
        scaled, source_rect = prepared
        if scaled.isNull() or source_rect.isEmpty():
            return False
        painter.drawPixmap(QRectF(rect), scaled, source_rect)
        return True

    def _paint_placeholder(self, painter: QPainter, rect: QRect) -> None:
        seed = int(hashlib.md5(self.post.key.encode("utf-8")).hexdigest()[:6], 16)
        palettes = [
            ("#FFF1E6", "#FFE3D0"),
            ("#FBECE3", "#F6DCCB"),
            ("#FFF4E9", "#FDE5D4"),
            ("#F8EDE6", "#F1D9C8"),
            ("#FFF0E4", "#F5DCC7"),
        ]
        start, end = palettes[seed % len(palettes)]
        gradient = QLinearGradient(rect.topLeft(), rect.bottomRight())
        gradient.setColorAt(0.0, QColor(start))
        gradient.setColorAt(1.0, QColor(end))
        painter.fillRect(rect, gradient)

        painter.setPen(QColor(140, 107, 90, 120))
        font = QFont("Microsoft YaHei UI", 11)
        font.setWeight(QFont.DemiBold)
        painter.setFont(font)
        painter.drawText(rect.adjusted(12, 0, -12, 0), Qt.AlignCenter, f"#{self.post.id}")
        painter.setPen(QColor(140, 107, 90, 90))
        small = QFont("Microsoft YaHei UI", 8)
        painter.setFont(small)
        painter.drawText(
            rect.adjusted(10, 0, -10, -10),
            Qt.AlignRight | Qt.AlignBottom,
            self._site_name,
        )

    def _paint_footer(self, painter: QPainter, rect: QRect) -> None:
        painter.fillRect(rect, QColor("#FFFDFB"))
        painter.setPen(QPen(QColor(245, 235, 228), 1))
        painter.drawLine(rect.left() + 10, rect.top(), rect.right() - 10, rect.top())

        font = QFont("Microsoft YaHei UI", 8)
        font.setWeight(QFont.DemiBold)
        painter.setFont(font)
        metrics = QFontMetrics(font)
        inner = rect.adjusted(11, 0, -11, 0)
        painter.setPen(QColor("#3A261D"))
        right_parts: list[str] = []
        if self.post.score:
            right_parts.append(f"★ {self.post.score}")
        if self.post.width and self.post.height:
            right_parts.append(f"{self.post.width}×{self.post.height}")
        if not right_parts:
            right_parts.append(self._site_name)
        right_text = ""
        right_width = 0
        if inner.width() >= 150:
            right_text = metrics.elidedText(
                "  ".join(right_parts), Qt.ElideRight, max(40, inner.width() // 2)
            )
            right_width = metrics.horizontalAdvance(right_text)
        left_width = (
            max(30, inner.width() - right_width - 8)
            if right_text
            else inner.width()
        )
        left_text = metrics.elidedText(
            f"#{self.post.id}", Qt.ElideRight, left_width
        )
        painter.drawText(inner, Qt.AlignLeft | Qt.AlignVCenter, left_text)
        if right_text:
            painter.setPen(QColor("#8C6B5A"))
            painter.drawText(inner, Qt.AlignRight | Qt.AlignVCenter, right_text)

    def _paint_rating(self, painter: QPainter, rect: QRect) -> None:
        rating = (self.post.rating or "").lower()
        if rating not in ("q", "e"):
            return
        color = QColor("#F0A060") if rating == "q" else QColor("#D9534F")
        badge = QRectF(rect.left() + 9, rect.top() + 9, 22, 20)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(0, 0, 0, 120))
        painter.drawRoundedRect(badge, 7, 7)
        font = QFont("Microsoft YaHei UI", 8)
        font.setWeight(QFont.Bold)
        painter.setFont(font)
        painter.setPen(color)
        painter.drawText(badge, Qt.AlignCenter, "Q" if rating == "q" else "E")

    def _paint_video_badge(self, painter: QPainter, rect: QRect) -> None:
        badge = QRectF(rect.left() + 9, rect.bottom() - 32, 56, 22)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(58, 38, 29, 190))
        painter.drawRoundedRect(badge, 7, 7)
        painter.setBrush(QColor(232, 132, 60, 245))
        painter.drawEllipse(QRectF(badge.left() + 5, badge.top() + 5, 12, 12))
        font = QFont("Microsoft YaHei UI", 7)
        font.setWeight(QFont.DemiBold)
        painter.setFont(font)
        painter.setPen(QColor("#FFFFFF"))
        painter.drawText(
            QRectF(badge.left() + 20, badge.top(), badge.width() - 22, badge.height()),
            Qt.AlignVCenter | Qt.AlignLeft,
            "视频",
        )

    def _paint_check(self, painter: QPainter) -> None:
        box = self._check_rect()
        painter.setPen(Qt.NoPen)
        if self._selected:
            painter.setBrush(QColor("#E8843C"))
            painter.drawRoundedRect(QRectF(box), 7, 7)
            painter.setPen(QPen(QColor("#FFFFFF"), 2))
            path = QPainterPath()
            path.moveTo(box.left() + 6, box.top() + box.height() / 2)
            path.lineTo(box.left() + 10, box.bottom() - 7)
            path.lineTo(box.right() - 5, box.top() + 6)
            painter.setBrush(Qt.NoBrush)
            painter.drawPath(path)
        else:
            painter.setBrush(QColor(255, 253, 251, 190))
            painter.drawRoundedRect(QRectF(box), 7, 7)
            painter.setPen(QPen(QColor(140, 107, 90, 150), 1.4))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(QRectF(box), 7, 7)

    def refresh_translation(self) -> None:
        # Only the tooltip depends on the tag dictionary now; no repaint.
        if self._show_badges:
            self.setToolTip(self._tooltip_text())

    def _check_rect(self) -> QRect:
        size = CHECK_SIZE
        return QRect(self.width() - size - 9, 9, size, size)

    # -- interaction -----------------------------------------------------
    def _tooltip_text(self) -> str:
        # Hover intentionally exposes no tag text: hover only highlights the
        # card border.  Tags remain available in the viewer sidebar.
        parts = [f"#{self.post.id} · {self._site_name}"]
        if self.post.width and self.post.height:
            parts.append(f"{self.post.width}×{self.post.height}")
        if self.post.score:
            parts.append(f"分数 {self.post.score}")
        return "\n".join(parts)

    def enterEvent(self, event) -> None:
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self.rect().contains(
            event.position().toPoint()
        ):
            if self._selectable and self._check_rect().contains(
                event.position().toPoint()
            ):
                self.set_selected(not self._selected)
            else:
                self.opened.emit(self.post)
            return
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event) -> None:
        menu = QMenu(self)
        open_action = menu.addAction("打开原站")
        copy_action = menu.addAction("复制原图链接")
        download_menu = menu.addMenu("下载")
        download_actions = {
            download_menu.addAction("下载缩略图"): "thumb",
            download_menu.addAction("下载大图"): "sample",
            download_menu.addAction("下载原文件"): "file",
        }
        tag_action = None
        if self.post.tags:
            from ..gallery.tags_cn import display_tag

            label = display_tag(self.post.tags[0])
            tag_action = menu.addAction(f"搜索标签「{label}」")
        chosen = menu.exec(event.globalPos())
        if chosen is None:
            return
        if chosen is open_action:
            self.action_requested.emit(self.post, "open")
        elif chosen is copy_action:
            self.action_requested.emit(self.post, "copy")
        elif chosen in download_actions:
            self.action_requested.emit(
                self.post, f"download:{download_actions[chosen]}"
            )
        elif tag_action is not None and chosen is tag_action:
            self.action_requested.emit(self.post, "tag")
