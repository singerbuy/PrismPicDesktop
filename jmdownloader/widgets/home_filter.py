"""Always-visible single-row category / tag chip bars for the home page."""
from __future__ import annotations

from typing import Callable, Iterable

from PySide6.QtCore import Qt, QPoint, Signal
from PySide6.QtWidgets import (
    QHBoxLayout, QInputDialog, QPushButton, QScrollArea, QSizePolicy, QWidget,
)

from .dialogs import ConfirmDialog


class FilterChipRow(QScrollArea):
    """One horizontal row of toggleable chips, scrollable with the mouse wheel.

    ``exclusive=True`` enforces single selection; clicking the active chip
    deselects it.  ``allow_custom=True`` enables ``+ 添加标签`` and removable
    custom tags while keeping default tags immutable.
    """

    selection_changed = Signal(list)

    def __init__(
        self,
        *,
        exclusive: bool = False,
        allow_custom: bool = False,
        on_toast: Callable[[str], None] | None = None,
        on_custom_tags_changed: Callable[[list[str]], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("FilterChipRow")
        self.setWidgetResizable(False)
        self.setFrameShape(QScrollArea.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setFixedHeight(42)
        self.setStyleSheet(
            "QScrollArea#FilterChipRow { background: transparent; border: none; }"
        )
        self._exclusive = exclusive
        self._allow_custom = allow_custom
        self._on_toast = on_toast
        self._on_custom_tags_changed = on_custom_tags_changed
        self._default_tags: list[str] = []
        self._custom_tags: list[str] = []
        self._selected: list[str] = []
        self._buttons: dict[str, QPushButton] = {}

        self.host = QWidget()
        self.host.setObjectName("Transparent")
        self.row = QHBoxLayout(self.host)
        self.row.setContentsMargins(0, 0, 0, 0)
        self.row.setSpacing(8)
        self.row.addStretch(1)
        self.setWidget(self.host)
        from ..gallery.tags_cn import connect_tag_refresh

        connect_tag_refresh(self, self._rebuild)

    # -- public ---------------------------------------------------------
    def set_items(
        self,
        default_items: Iterable[str],
        custom_items: Iterable[str] | None = None,
    ) -> None:
        self._default_tags = [
            str(t).strip() for t in default_items if str(t).strip()
        ]
        self._custom_tags = [
            str(t).strip() for t in (custom_items or []) if str(t).strip()
        ]
        self._selected = [t for t in self._selected if self._has_tag(t)]
        self._rebuild()

    @property
    def selected(self) -> list[str]:
        return list(self._selected)

    def set_selected(self, items: Iterable[str]) -> None:
        cleaned: list[str] = []
        for item in items or []:
            name = str(item).strip()
            if name and self._has_tag(name) and name not in cleaned:
                cleaned.append(name)
        if self._exclusive:
            cleaned = cleaned[:1]
        self._selected = cleaned
        self._sync_buttons()
        self.selection_changed.emit(list(self._selected))

    @property
    def custom_tags(self) -> list[str]:
        return list(self._custom_tags)

    def ensure_visible(self, text: str) -> None:
        button = self._buttons.get(text)
        if button is not None:
            self.ensureWidgetVisible(button)

    # -- internals ------------------------------------------------------
    def _has_tag(self, tag: str) -> bool:
        return tag in self._default_tags or tag in self._custom_tags

    def _notify_default_immutable(self) -> None:
        if callable(self._on_toast):
            self._on_toast("默认标签不可删除")

    def _persist_custom(self) -> None:
        if callable(self._on_custom_tags_changed):
            self._on_custom_tags_changed(list(self._custom_tags))

    def _rebuild(self) -> None:
        while self.row.count() > 1:
            item = self.row.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._buttons.clear()

        if self._allow_custom:
            add = QPushButton("+ 添加标签")
            add.setObjectName("AddTagChip")
            add.setCursor(Qt.PointingHandCursor)
            add.setStyleSheet(
                "background: #FFF3EA; color: #CC7435; border: 1px dashed #E8843C;"
                "border-radius: 10px; padding: 5px 14px; font-size: 12px;"
                "min-height: 28px; font-weight: 600;"
            )
            add.clicked.connect(lambda: self._prompt_add_tag())
            self.row.insertWidget(self.row.count() - 1, add)

        from ..gallery.tags_cn import display_tag

        for tag in self._default_tags + self._custom_tags:
            custom = tag in self._custom_tags
            chip = QPushButton(display_tag(tag, max_len=24))
            chip.setObjectName("CategoryChip")
            chip.setProperty("class", "chip")
            chip.setCheckable(True)
            chip.setCursor(Qt.PointingHandCursor)
            chip.setChecked(tag in self._selected)
            chip.setToolTip(
                f"自定义标签「{tag}」· 右键或点击 × 删除" if custom
                else (f"默认标签「{tag}」不可删除" if self._allow_custom else f"按分类「{tag}」筛选")
            )
            chip.clicked.connect(
                lambda _checked=False, key=tag: self._toggle(key)
            )
            if self._allow_custom:
                chip.setContextMenuPolicy(Qt.CustomContextMenu)
                chip.customContextMenuRequested.connect(
                    lambda _pos, key=tag, is_custom=custom: (
                        self._confirm_delete_tag(key) if is_custom
                        else self._notify_default_immutable()
                    )
                )
            self._buttons[tag] = chip

            if custom:
                host = QWidget()
                host.setObjectName("Transparent")
                host.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
                hl = QHBoxLayout(host)
                hl.setContentsMargins(0, 0, 0, 0)
                hl.setSpacing(2)
                hl.addWidget(chip)
                remove = QPushButton("×")
                remove.setFixedSize(18, 24)
                remove.setCursor(Qt.PointingHandCursor)
                remove.setToolTip(f"删除自定义标签「{tag}」")
                remove.setStyleSheet(
                    "background: transparent; color: #A28571; border: none;"
                    "font-size: 15px; font-weight: 700; padding: 0px;"
                )
                remove.clicked.connect(
                    lambda _checked=False, key=tag: self._confirm_delete_tag(key)
                )
                hl.addWidget(remove)
                self.row.insertWidget(self.row.count() - 1, host)
            else:
                self.row.insertWidget(self.row.count() - 1, chip)

        self._resize_host()
        self._sync_buttons()

    def _resize_host(self) -> None:
        spacing = max(0, self.row.spacing())
        total = spacing
        for index in range(self.row.count()):
            item = self.row.itemAt(index)
            widget = item.widget()
            if widget is not None:
                total += widget.sizeHint().width() + spacing
        self.host.setFixedWidth(max(self.viewport().width(), total + 4))
        self.host.setFixedHeight(self.height() - 2)

    def _sync_buttons(self) -> None:
        for tag, button in self._buttons.items():
            checked = tag in self._selected
            if button.isChecked() != checked:
                button.setChecked(checked)

    def _toggle(self, tag: str) -> None:
        if self._exclusive:
            self._selected = [] if tag in self._selected else [tag]
        elif tag in self._selected:
            self._selected = [t for t in self._selected if t != tag]
        else:
            self._selected = self._selected + [tag]
        self._sync_buttons()
        self.selection_changed.emit(list(self._selected))

    def _prompt_add_tag(self) -> None:
        text, ok = QInputDialog.getText(self, "添加标签", "自定义标签名称：")
        tag = str(text or "").strip()
        if not ok or not tag:
            return
        if self._has_tag(tag):
            if callable(self._on_toast):
                self._on_toast("标签已存在")
            return
        self._custom_tags.append(tag)
        self._selected = self._selected + [tag]
        self._rebuild()
        self._persist_custom()
        self.selection_changed.emit(list(self._selected))

    def _confirm_delete_tag(self, tag: str) -> None:
        if tag not in self._custom_tags:
            self._notify_default_immutable()
            return
        if not ConfirmDialog.ask(
            self, "删除标签", f"删除自定义标签「{tag}」？", "删除", danger=True
        ):
            return
        self._custom_tags = [t for t in self._custom_tags if t != tag]
        self._selected = [t for t in self._selected if t != tag]
        self._rebuild()
        self._persist_custom()
        self.selection_changed.emit(list(self._selected))

    def wheelEvent(self, event) -> None:
        # Turn vertical wheel input over the chip row into horizontal scrolling.
        delta = event.angleDelta().y() or event.angleDelta().x()
        bar = self.horizontalScrollBar()
        if bar.maximum() > 0 and delta:
            bar.setValue(bar.value() - int(delta * 0.8))
            event.accept()
            return
        super().wheelEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.row.count() > 1:
            self._resize_host()


class SiteChipRow(QScrollArea):
    """Horizontal single-select row of site buttons for the gallery page."""

    selection_changed = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("SiteChipRow")
        self.setWidgetResizable(False)
        self.setFrameShape(QScrollArea.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setFixedHeight(42)
        self.setStyleSheet(
            "QScrollArea#SiteChipRow { background: transparent; border: none; }"
        )
        self._buttons: dict[str, QPushButton] = {}
        self._current = ""
        self.host = QWidget()
        self.host.setObjectName("Transparent")
        self.row = QHBoxLayout(self.host)
        self.row.setContentsMargins(0, 0, 0, 0)
        self.row.setSpacing(8)
        self.row.addStretch(1)
        self.setWidget(self.host)

    def set_items(self, items: Iterable[tuple[str, str]]) -> None:
        """Replace buttons with ``(site_id, display_name)`` pairs."""
        while self.row.count() > 1:
            item = self.row.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._buttons.clear()
        for site_id, name in items:
            key = str(site_id or "")
            title = str(name or key)
            if not key or key in self._buttons:
                continue
            chip = QPushButton(title)
            chip.setObjectName("CategoryChip")
            chip.setProperty("class", "chip")
            chip.setCheckable(True)
            chip.setCursor(Qt.PointingHandCursor)
            chip.setToolTip(title)
            chip.clicked.connect(
                lambda _checked=False, value=key: self.set_selected(value, emit=True)
            )
            self._buttons[key] = chip
            self.row.insertWidget(self.row.count() - 1, chip)
        self._resize_host()
        if self._current not in self._buttons:
            self._current = next(iter(self._buttons), "")
        self._sync_buttons()

    @property
    def current(self) -> str:
        return self._current

    def set_selected(self, site_id: str, *, emit: bool = False) -> None:
        key = str(site_id or "")
        if key not in self._buttons:
            return
        self._current = key
        self._sync_buttons()
        if emit:
            self.selection_changed.emit(key)

    def ensure_visible(self, site_id: str) -> None:
        button = self._buttons.get(str(site_id or ""))
        if button is not None:
            self.ensureWidgetVisible(button)

    def _sync_buttons(self) -> None:
        for key, button in self._buttons.items():
            checked = key == self._current
            if button.isChecked() != checked:
                button.setChecked(checked)

    def _resize_host(self) -> None:
        spacing = max(0, self.row.spacing())
        total = spacing
        for index in range(self.row.count()):
            item = self.row.itemAt(index)
            widget = item.widget()
            if widget is not None:
                total += widget.sizeHint().width() + spacing
        self.host.setFixedWidth(max(self.viewport().width(), total + 4))
        self.host.setFixedHeight(self.height() - 2)

    def wheelEvent(self, event) -> None:
        delta = event.angleDelta().y() or event.angleDelta().x()
        bar = self.horizontalScrollBar()
        if bar.maximum() > 0 and delta:
            bar.setValue(bar.value() - int(delta * 0.8))
            event.accept()
            return
        super().wheelEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._resize_host()
