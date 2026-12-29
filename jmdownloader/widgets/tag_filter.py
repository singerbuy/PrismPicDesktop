"""Multi-select tag filter used by the search page.

The option labels intentionally mirror the category catalog, so the search page
offers exactly the same choices as the category page.  Selecting a tag adds it
to the JM search query (``+tag``); clicking it again removes it.
"""
from __future__ import annotations

from typing import Iterable

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..config import TAG_FILTERS
from ..theme import icon
from .base import label, text_button
from .layout import FlowLayout


class TagFilterBar(QFrame):
    """A wrapping row of toggleable tag chips with a live selection summary."""

    changed = Signal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        options: Iterable[dict[str, str]] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setProperty("card", "soft")
        self._options = list(options if options is not None else TAG_FILTERS)
        self._buttons: dict[str, QPushButton] = {}
        self._suppress = False
        self._build()
        from ..gallery.tags_cn import connect_tag_refresh

        connect_tag_refresh(self, self._rebuild_labels)

    def _display_option(self, option: dict[str, str]) -> str:
        """Show the dictionary translation when available, else the Chinese name."""
        name = str(option.get("name") or "")
        query = str(option.get("query") or name)
        from ..gallery.tags_cn import translate_tag

        return translate_tag(query) or name

    def _hint_option(self, option: dict[str, str]) -> str:
        name = str(option.get("name") or "")
        query = str(option.get("query") or name)
        display = self._display_option(option)
        return f"{display}（{query}）" if display != query else display

    def _rebuild_labels(self) -> None:
        if not hasattr(self, "_buttons"):
            return
        for option in self._options:
            name = str(option.get("name") or "")
            button = self._buttons.get(name)
            if button is not None:
                button.setText(self._display_option(option))
        self._refresh_summary()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 10, 14, 11)
        outer.setSpacing(8)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(8)

        badge = QLabel()
        badge.setFixedSize(25, 25)
        badge.setAlignment(Qt.AlignCenter)
        badge.setPixmap(icon("grid", "#E8843C", 14).pixmap(14, 14))
        badge.setStyleSheet(
            "background: rgba(232, 132, 60, 24);"
            "border: 1px solid rgba(232, 132, 60, 38);"
            "border-radius: 8px;"
        )
        header.addWidget(badge)

        title = label("标签筛选", "h3")
        title.setStyleSheet("font-size: 12px; font-weight: 700;")
        header.addWidget(title)
        header.addWidget(
            label("与分类一致 · 点击添加，再次点击移除", "dim")
        )
        header.addStretch(1)

        self.summary = label("未选择标签", "dim")
        self.summary.setStyleSheet("color: #A28571; font-size: 11px;")
        header.addWidget(self.summary)

        self.clear_btn = text_button("清除标签", "close", cls="ghost", icon_size=12)
        self.clear_btn.setToolTip("移除全部已选标签")
        self.clear_btn.clicked.connect(lambda: self.clear())
        self.clear_btn.hide()
        header.addWidget(self.clear_btn)
        outer.addLayout(header)

        self.chip_container = QWidget()
        self.chip_container.setSizePolicy(
            QSizePolicy.Expanding, QSizePolicy.Minimum
        )
        self.flow = FlowLayout(
            self.chip_container, margin=0, h_spacing=8, v_spacing=8
        )
        for option in self._options:
            self._add_chip(option)
        outer.addWidget(self.chip_container)

    def _add_chip(self, option: dict[str, str]) -> None:
        name = str(option.get("name") or "")
        query = str(option.get("query") or name)
        if not name:
            return
        button = QPushButton(self._display_option(option))
        button.setCheckable(True)
        button.setProperty("class", "chip")
        button.setCursor(Qt.PointingHandCursor)
        button.setToolTip(f"搜索标签「{self._hint_option(option)}」")
        button.toggled.connect(
            lambda checked, opt=dict(option): self._on_toggled(opt, checked)
        )
        self._buttons[name] = button
        self.flow.addWidget(button)

    # ------------------------------------------------------------------
    def _on_toggled(self, option: dict[str, str], checked: bool) -> None:
        name = str(option.get("name") or "")
        query = str(option.get("query") or name)
        button = self._buttons.get(name)
        if button is not None:
            hint = self._hint_option(option)
            button.setToolTip(
                f"移除标签「{hint}」" if checked else f"搜索标签「{hint}」"
            )
        self._refresh_summary()
        if not self._suppress:
            self.changed.emit()

    def _refresh_summary(self) -> None:
        names = self.selected_names()
        count = len(names)
        if not count:
            self.summary.setText("未选择标签")
            self.summary.setStyleSheet("color: #A28571; font-size: 11px;")
            self.summary.setToolTip("")
            self.clear_btn.hide()
            return
        joined = " · ".join(self._display_option(o) for o in self.selected())
        self.summary.setText(f"已选 {count} 个：{joined}")
        self.summary.setStyleSheet("color: #CC7435; font-size: 11px;")
        self.summary.setToolTip(joined)
        self.clear_btn.show()

    # ------------------------------------------------------------------
    def selected(self) -> list[dict[str, str]]:
        selected: list[dict[str, str]] = []
        for option in self._options:
            button = self._buttons.get(str(option.get("name")))
            if button is not None and button.isChecked():
                selected.append(option)
        return selected

    def selected_names(self) -> list[str]:
        return [str(option.get("name") or "") for option in self.selected()]

    def selected_queries(self) -> list[str]:
        return [
            str(option.get("query") or option.get("name") or "")
            for option in self.selected()
        ]

    def is_filtering(self) -> bool:
        return any(button.isChecked() for button in self._buttons.values())

    def clear(self, *, emit: bool = True) -> None:
        if not self.is_filtering():
            return
        self._suppress = True
        try:
            for button in self._buttons.values():
                button.setChecked(False)
        finally:
            self._suppress = False
        self._refresh_summary()
        if emit:
            self.changed.emit()
