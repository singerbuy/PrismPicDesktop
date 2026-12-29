"""Waterfall album cell: cover on top, title below, category / translation badges."""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont, QFontMetrics, QPainterPath, QPixmap
from PySide6.QtWidgets import (
    QFrame, QLabel, QSizePolicy, QVBoxLayout, QWidget,
)

from ..config import CATEGORIES, COLORS
from ..gallery.models import GalleryPost
from ..models import AlbumSummary
from .base import CoverLabel

_CATEGORY_NAMES = {str(item["id"]): str(item["name"]) for item in CATEGORIES}
_CATEGORY_ALIASES = {
    "doujin": "同人", "single": "单本", "short": "短篇",
    "hanman": "韩漫", "meiman": "美漫", "cosplay": "Cosplay",
    "3d": "3D", "another": "其他",
}
_TRANSLATION_MARKERS = (
    "汉化", "漢化", "中文", "chinese", "简体", "簡體", "繁體",
    "汉化组", "漢化組", "中國翻譯", "中国翻译", "中文翻譯", "中文翻译",
)


def is_chinese_translated(album: AlbumSummary) -> bool:
    """Detect Chinese fan-translation from JM category / tags / title metadata."""
    parts = [album.category, album.category_sub, album.title, *album.tags]
    raw = album.raw or {}
    for key in ("category", "category_sub", "tags", "name", "title"):
        value = raw.get(key)
        if isinstance(value, (list, tuple)):
            parts.extend(str(item) for item in value)
        elif isinstance(value, dict):
            parts.append(str(value.get("title") or value.get("name") or ""))
        elif value:
            parts.append(str(value))
    return any(
        marker in str(part).casefold()
        for part in parts if part
        for marker in _TRANSLATION_MARKERS
    )


def display_category(album: AlbumSummary) -> str:
    for value in (album.category, album.category_sub):
        text = str(value or "").strip()
        if not text:
            continue
        if text in _CATEGORY_NAMES.values():
            return text
        lowered = text.casefold()
        if lowered in _CATEGORY_ALIASES:
            return _CATEGORY_ALIASES[lowered]
        for name in _CATEGORY_NAMES.values():
            if name.casefold() == lowered:
                return name
    return str(album.category or "").strip()


def _elide_to_lines(text: str, font: QFont, width: int, max_lines: int = 2) -> str:
    metrics = QFontMetrics(font)
    lines: list[str] = []
    current = ""
    for char in text:
        if char == "\n":
            lines.append(current)
            current = ""
            continue
        candidate = current + char
        if metrics.horizontalAdvance(candidate) > width and current:
            lines.append(current)
            current = char
            if len(lines) == max_lines:
                break
        else:
            current = candidate
    if len(lines) < max_lines and current:
        lines.append(current)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
    if len(lines) == max_lines:
        last = lines[-1]
        # Leave room for an ellipsis on the final line.
        while last and metrics.horizontalAdvance(last + "…") > width:
            last = last[:-1]
        lines[-1] = last.rstrip() + "…"
    return "\n".join(lines)


class WaterfallAlbumCard(QFrame):
    """Uniform grid cell: cover fills the cell, title beneath, badges top-right."""

    opened = Signal(str)

    PADDING = 10
    TITLE_HEIGHT = 42
    COVER_RATIO = 1.34  # identical height/width ratio for every card

    def __init__(self, album: AlbumSummary, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.album = album
        self.setObjectName("WaterfallCard")
        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(self.PADDING, self.PADDING, self.PADDING, self.PADDING)
        outer.setSpacing(8)

        self.cover_host = QWidget(self)
        # Proportional center crop: keep the source's full width or height and
        # crop the overflowing edge, never stretch/distort the image.
        self.cover = CoverLabel(
            200, 268, 10, self.cover_host,
            show_placeholder_text=False,
        )
        self.cover.move(0, 0)
        self.cover.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._load_cover()

        badge_box = QWidget(self.cover_host)
        badge_layout = QVBoxLayout(badge_box)
        badge_layout.setContentsMargins(0, 0, 0, 0)
        badge_layout.setSpacing(4)
        badge_layout.setAlignment(Qt.AlignTop | Qt.AlignRight)
        badge_box.setAttribute(Qt.WA_TransparentForMouseEvents)

        category = display_category(album)
        if category:
            cat_badge = QLabel(category, badge_box)
            cat_badge.setObjectName("CategoryBadge")
            cat_badge.setAlignment(Qt.AlignCenter)
            cat_badge.setStyleSheet(
                "background: #000000; color: #FFFFFF; border-radius: 5px;"
                "padding: 3px 7px; font-size: 10px; font-weight: 700;"
            )
            cat_badge.setAttribute(Qt.WA_TransparentForMouseEvents)
            badge_layout.addWidget(cat_badge, 0, Qt.AlignRight)
        if is_chinese_translated(album):
            cn_badge = QLabel("汉化", badge_box)
            cn_badge.setObjectName("ChineseBadge")
            cn_badge.setAlignment(Qt.AlignCenter)
            cn_badge.setStyleSheet(
                f"background: {COLORS['accent']}; color: #FFFFFF; border-radius: 5px;"
                "padding: 3px 7px; font-size: 10px; font-weight: 700;"
            )
            cn_badge.setAttribute(Qt.WA_TransparentForMouseEvents)
            badge_layout.addWidget(cn_badge, 0, Qt.AlignRight)
        self._badge_box = badge_box
        self._badge_box.adjustSize()

        self.title = QLabel(self)
        self.title.setObjectName("WaterfallTitle")
        self.title.setWordWrap(True)
        self.title.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.title.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.title.setToolTip(album.display_title)
        outer.addWidget(self.cover_host)
        outer.addWidget(self.title)

    def _title_font(self) -> QFont:
        font = QFont("Microsoft YaHei UI", 9)
        font.setWeight(QFont.DemiBold)
        return font

    def _load_cover(self) -> None:
        self.cover.load(self.album.id, self.album.cover_url)

    def prepare_card_width(self, width: int) -> None:
        width = max(80, int(width))
        if getattr(self, "_prepared_card_width", None) == width:
            return
        self._prepared_card_width = width
        inner = width - self.PADDING * 2
        cover_height = max(90, round(inner * self.COVER_RATIO))
        self.setFixedWidth(width)
        self.cover_host.setFixedSize(inner, cover_height)
        self.cover.setFixedSize(inner, cover_height)
        self._badge_box.setFixedWidth(inner)
        self._badge_box.adjustSize()
        self._badge_box.move(0, 8)
        font = self._title_font()
        self.title.setFont(font)
        self.title.setText(_elide_to_lines(self.album.display_title, font, inner, 2))
        self.title.setFixedSize(inner, self.TITLE_HEIGHT)
        self.updateGeometry()

    def height_for_width(self, width: int) -> int:
        inner = max(80, int(width)) - self.PADDING * 2
        cover_height = max(90, round(inner * self.COVER_RATIO))
        return self.PADDING * 2 + cover_height + 8 + self.TITLE_HEIGHT

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            self.opened.emit(self.album.id)
        super().mouseReleaseEvent(event)


class CosplayCard(WaterfallAlbumCard):
    """Same uniform cell as the home page, with gallery-cached cover images."""

    def __init__(
        self,
        album: AlbumSummary,
        thumbs,
        post: GalleryPost,
        referer: str = "",
        parent: QWidget | None = None,
    ) -> None:
        self._thumbs = thumbs
        self._post = post
        self._referer = referer
        self._thumb_url = ""
        self._thumb_bucket = 0
        super().__init__(album, parent)

    def _target_bucket(self) -> int:
        try:
            ratio = max(1.0, min(3.0, float(self.cover.devicePixelRatioF())))
        except Exception:
            ratio = 1.0
        return max(240, min(1800, int(round(max(self.cover.width(), 200) * ratio * 1.1))))

    def _request_cover(self, bucket: int) -> None:
        url = str(self.album.cover_url or "").strip()
        if not url or self._thumbs is None:
            return
        self._thumb_url = url
        self._thumb_bucket = bucket
        self._thumbs.request(
            self._post.site,
            url,
            referer=self._referer,
            bucket=bucket,
            callback=self._on_thumb,
        )

    def _load_cover(self) -> None:
        self._request_cover(self._target_bucket())

    def _on_thumb(self, pixmap: QPixmap | None) -> None:
        if pixmap is None or pixmap.isNull():
            return
        self.cover.set_cover(pixmap)

    def prepare_card_width(self, width: int) -> None:
        previous = getattr(self, "_prepared_card_width", None)
        super().prepare_card_width(width)
        if previous is not None and self.album.cover_url:
            target = self._target_bucket()
            if target > self._thumb_bucket * 1.18:
                self._request_cover(target)
