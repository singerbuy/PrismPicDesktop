"""Album cards and the chapter-selectable search result card."""
from __future__ import annotations

from typing import Iterable

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..config import COLORS
from ..models import AlbumSummary
from ..theme import ACCENT, GOLD, PURPLE, icon
from .base import CoverLabel, TagButton, TagLabel, label, text_button

CARD_WIDTH = 252


class AlbumCard(QFrame):
    opened = Signal(str)
    selection_changed = Signal()

    def __init__(
        self,
        album: AlbumSummary,
        parent: QWidget | None = None,
        *,
        rank: int = 0,
        selectable: bool = False,
        category_text: str = "",
    ) -> None:
        super().__init__(parent)
        self.album = album
        self._selectable = selectable
        self._selected = False
        self.setObjectName("AlbumCard")
        self.setProperty("selected", False)
        self.setFixedWidth(CARD_WIDTH)
        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(9, 9, 9, 11)
        outer.setSpacing(9)

        cover_box = QWidget(self)
        cover_box.setFixedSize(CARD_WIDTH - 18, 312)
        self.cover_box = cover_box
        self.cover = CoverLabel(CARD_WIDTH - 18, 312, 11, cover_box)
        self.cover.move(0, 0)
        self.cover.clicked.connect(self._emit_open)
        self.cover.load(album.id, album.cover_url)
        if rank:
            color = GOLD if rank <= 3 else "#3A261D"
            self.cover.set_badge(f"#{rank}", color)
        if selectable:
            self.checkbox = QCheckBox(cover_box)
            self.checkbox.setFixedSize(24, 24)
            self.checkbox.move(CARD_WIDTH - 18 - 34, 10)
            self.checkbox.setStyleSheet(
                "QCheckBox { background: transparent; }"
                "QCheckBox::indicator { width: 22px; height: 22px; border-radius: 7px;"
                " background: rgba(255, 255, 255, 225); border: 1.5px solid #A28571; }"
                "QCheckBox::indicator:hover { border-color: #CC7435; background: rgba(232, 132, 60, 64); }"
                "QCheckBox::indicator:checked { background: #E8843C; border-color: #E8843C;"
                ' image: url(":/assets/icons/check.svg"); }'
            )
            self.checkbox.toggled.connect(self._on_checked)
            self.checkbox.setCursor(Qt.PointingHandCursor)
            self.checkbox.setToolTip("选择此作品")
        outer.addWidget(cover_box)

        title = label(album.display_title, "h3", wrap=True)
        title.setFixedHeight(42)
        title.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        title.setAttribute(Qt.WA_TransparentForMouseEvents)
        title.setToolTip(album.display_title)
        outer.addWidget(title)

        meta = QHBoxLayout()
        meta.setContentsMargins(0, 0, 0, 0)
        meta.setSpacing(6)
        author = label(f"@{album.display_author}", "muted")
        author.setStyleSheet("font-size: 11px; color: #8C6B5A;")
        author.setAttribute(Qt.WA_TransparentForMouseEvents)
        meta.addWidget(author)
        meta.addStretch(1)
        display_category = category_text or album.category
        if display_category:
            cat = label(display_category, "tag")
            cat.setStyleSheet(
                "background: rgba(232, 132, 60, 26); color: #CC7435; border: 1px solid rgba(232, 132, 60, 41);"
                "border-radius: 7px; padding: 2px 7px; font-size: 10px;"
            )
            cat.setAttribute(Qt.WA_TransparentForMouseEvents)
            meta.addWidget(cat)
        outer.addLayout(meta)

        tags_row = QHBoxLayout()
        tags_row.setContentsMargins(0, 0, 0, 0)
        tags_row.setSpacing(5)
        for tag in album.tags[:2]:
            chip = TagLabel(tag)
            chip.setAttribute(Qt.WA_TransparentForMouseEvents)
            tags_row.addWidget(chip)
        if not album.tags:
            hint = label("点击查看详情", "dim")
            hint.setAttribute(Qt.WA_TransparentForMouseEvents)
            tags_row.addWidget(hint)
        tags_row.addStretch(1)
        outer.addLayout(tags_row)

    def _emit_open(self) -> None:
        self.opened.emit(self.album.id)

    def set_card_width(self, width: int) -> None:
        """Scale the card (used by the fixed 5-column home ranking grid)."""
        width = max(150, int(width))
        if width == self.width():
            return
        inner = max(132, width - 18)
        cover_height = max(176, round(inner * 4 / 3))
        self.setFixedWidth(width)
        self.cover_box.setFixedSize(inner, cover_height)
        self.cover.setFixedSize(inner, cover_height)
        if hasattr(self, "checkbox"):
            self.checkbox.move(inner - 34, 10)
        self.updateGeometry()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._emit_open()
        super().mouseReleaseEvent(event)

    def _on_checked(self, checked: bool) -> None:
        self._selected = checked
        self.setProperty("selected", checked)
        self.style().unpolish(self)
        self.style().polish(self)
        self.selection_changed.emit()

    def is_selected(self) -> bool:
        return self._selected

    def set_selected(self, value: bool) -> None:
        if hasattr(self, "checkbox"):
            self.checkbox.setChecked(value)


class SearchResultCard(QFrame):
    open_requested = Signal(str)
    whole_download_requested = Signal(str)
    tag_requested = Signal(str)

    CARD_MIN_WIDTH = 240
    COVER_MIN_WIDTH = 84
    COVER_MAX_WIDTH = 176
    CARD_CHROME_HEIGHT = 92

    def __init__(self, album: AlbumSummary, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.album = album
        self._card_width = 486
        self.setObjectName("SearchResultCard")
        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.setMinimumWidth(self.CARD_MIN_WIDTH)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        header = QHBoxLayout()
        header.setSpacing(14)
        self.cover = CoverLabel(126, 168, 11, self)
        self.cover.load(album.id, album.cover_url)
        self.cover.clicked.connect(lambda: self.open_requested.emit(self.album.id))
        header.addWidget(self.cover, 0, Qt.AlignTop)

        info = QVBoxLayout()
        info.setContentsMargins(0, 1, 0, 1)
        info.setSpacing(6)
        top = QHBoxLayout()
        top.setSpacing(7)
        cat_text = " / ".join(x for x in (album.category, album.category_sub) if x) or "JM 作品"
        cat = label(cat_text, "tag")
        cat.setStyleSheet(
            "background: rgba(232, 132, 60, 26); border: 1px solid rgba(232, 132, 60, 41);"
            "color: #F0A060; border-radius: 7px; padding: 2px 7px; font-size: 10px;"
        )
        cat.setAttribute(Qt.WA_TransparentForMouseEvents)
        top.addWidget(cat)
        id_label = label(f"JM{album.id}", "dim")
        id_label.setAttribute(Qt.WA_TransparentForMouseEvents)
        top.addWidget(id_label)
        top.addStretch(1)
        info.addLayout(top)

        title = label(album.display_title, "h3", wrap=True)
        title.setFixedHeight(44)
        title.setToolTip(album.display_title)
        title.setAttribute(Qt.WA_TransparentForMouseEvents)
        info.addWidget(title)

        author = label(f"作者  {album.display_author}", "muted")
        author.setStyleSheet("font-size: 11px;")
        author.setAttribute(Qt.WA_TransparentForMouseEvents)
        info.addWidget(author)

        tags = QHBoxLayout()
        tags.setSpacing(5)
        self._tag_buttons: list[TagButton] = []
        for tag in album.tags[:3]:
            chip = TagButton(tag)
            chip.tag_clicked.connect(self.tag_requested.emit)
            tags.addWidget(chip)
            self._tag_buttons.append(chip)
        tags.addStretch(1)
        info.addLayout(tags)
        info.addStretch(1)

        hint = label("点击卡片查看详情 · 支持在线阅读", "dim")
        hint.setAttribute(Qt.WA_TransparentForMouseEvents)
        hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        info.addWidget(hint)
        self.hint = hint
        header.addLayout(info, 1)
        root.addLayout(header)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        actions.addStretch(1)
        self.detail_btn = text_button("查看详情", "external", cls="ghost", color="#8C6B5A", icon_size=14)
        self.detail_btn.clicked.connect(lambda: self.open_requested.emit(self.album.id))
        self.whole_btn = text_button("下载整本", "download", cls="primary", icon_size=14)
        self.whole_btn.clicked.connect(lambda: self.whole_download_requested.emit(self.album.id))
        actions.addWidget(self.detail_btn)
        actions.addWidget(self.whole_btn)
        root.addLayout(actions)

    # ------------------------------------------------------------------
    # Responsive sizing: the results grid hands every card an equal cell
    # width and asks for the matching height.
    # ------------------------------------------------------------------
    @classmethod
    def _cover_width_for(cls, width: int) -> int:
        scaled = round(width * 0.26)
        return max(cls.COVER_MIN_WIDTH, min(cls.COVER_MAX_WIDTH, scaled))

    @staticmethod
    def _info_min_height(width: int) -> int:
        # The hint line is hidden in narrow cells, so the info column can be
        # shorter without clipping the title, author and tag rows.
        return 132 if width < 380 else 156

    def height_for_width(self, width: int) -> int:
        width = max(1, int(width))
        cover_height = round(self._cover_width_for(width) * 4 / 3)
        return max(cover_height, self._info_min_height(width)) + self.CARD_CHROME_HEIGHT

    def prepare_card_width(self, width: int) -> None:
        width = max(1, int(width))
        if width == self._card_width:
            return
        self._card_width = width
        cover_width = self._cover_width_for(width)
        self.cover.setFixedSize(cover_width, round(cover_width * 4 / 3))
        self.hint.setVisible(width >= 380)
        self._fit_tag_chips(width, cover_width)

    def _fit_tag_chips(self, width: int, cover_width: int) -> None:
        """Show as many tag chips as the info column can fit."""
        if not self._tag_buttons:
            return
        available = width - 28 - 14 - cover_width
        used = 0
        shown = 0
        for chip in self._tag_buttons:
            need = chip.sizeHint().width() + (5 if shown else 0)
            if used + need <= available:
                chip.show()
                used += need
                shown += 1
            else:
                chip.hide()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            self.open_requested.emit(self.album.id)
        super().mouseReleaseEvent(event)
