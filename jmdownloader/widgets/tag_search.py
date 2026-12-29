"""Tag search field with a Chinese dictionary autocomplete popup."""
from __future__ import annotations

from PySide6.QtCore import QPoint, Qt, QTimer, Signal
from PySide6.QtWidgets import QLineEdit, QListWidget, QListWidgetItem

from ..gallery.tags_cn import TagSuggestion, TagTranslationStore


class TagSearchEdit(QLineEdit):
    """Multi-tag input; the popup only replaces the token under the cursor."""

    search_requested = Signal(str)

    def __init__(
        self,
        store: TagTranslationStore,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._store = store
        self._suggestions: list[TagSuggestion] = []
        self._token_span = (0, 0)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(150)
        self._timer.timeout.connect(self._refresh_popup)

        self._popup = QListWidget()
        self._popup.setWindowFlags(Qt.Popup | Qt.FramelessWindowHint)
        self._popup.setFocusPolicy(Qt.NoFocus)
        self._popup.setMouseTracking(True)
        self._popup.setStyleSheet(
            "QListWidget { background: #FFFFFF; color: #3A261D;"
            " border: 1px solid #F5EBE4; border-radius: 9px;"
            " padding: 4px; outline: 0; font-size: 12px; }"
            "QListWidget::item { padding: 6px 9px; border-radius: 6px; }"
            "QListWidget::item:hover, QListWidget::item:selected {"
            " background: #FFF3EA; color: #CC7435; }"
        )
        self._popup.itemClicked.connect(self._on_item_clicked)

        self.textEdited.connect(lambda _text: self._schedule())
        self.cursorPositionChanged.connect(lambda _old, _new: self._schedule())
        self.returnPressed.connect(self._on_return)
        self.destroyed.connect(self._on_destroyed)

    def _on_destroyed(self, *_args) -> None:
        # During application shutdown Qt may already have deleted the popup
        # (it is a top-level tool window); deleting it again raises from
        # libshiboken and was logged as an uncaught exception in packaged runs.
        try:
            self._popup.deleteLater()
        except RuntimeError:
            pass

    # -- input -----------------------------------------------------------
    def _schedule(self) -> None:
        if self.text().strip():
            self._timer.start()
        else:
            self._hide_popup()

    def _token_at_cursor(self) -> tuple[str, int, int, str]:
        text = self.text()
        position = max(0, min(self.cursorPosition(), len(text)))
        before = text[:position]
        start = max(before.rfind(" "), before.rfind("\t")) + 1
        token = text[start:position]
        prefix = "-" if token.startswith("-") else ""
        query = token[len(prefix):]
        return query, start, position, prefix

    def _refresh_popup(self) -> None:
        query, start, end, prefix = self._token_at_cursor()
        if not query or self._store.count <= 0:
            self._hide_popup()
            return
        suggestions = self._store.suggest(query, limit=12)
        if not suggestions:
            self._hide_popup()
            return
        self._suggestions = suggestions
        self._token_span = (start, end)
        self._popup.clear()
        for suggestion in suggestions:
            item = QListWidgetItem(suggestion.display)
            item.setData(Qt.UserRole, suggestion.tag)
            item.setToolTip(
                f"{suggestion.tag}（{suggestion.translation}）"
                if suggestion.translation
                else suggestion.tag
            )
            self._popup.addItem(item)
        if prefix:
            # Keep the exclusion marker visible in the popup hint.
            self._popup.setToolTip("以 - 开头表示排除该标签")
        self._popup.setCurrentRow(0)
        self._show_popup()

    def _show_popup(self) -> None:
        try:
            row_height = 28
            rows = min(10, max(1, self._popup.count()))
            width = max(self.width(), 330)
            height = min(300, rows * row_height + 10)
            self._popup.setFixedWidth(width)
            self._popup.setFixedHeight(height)
            origin = self.mapToGlobal(QPoint(0, self.height() + 2))
            self._popup.move(origin)
            self._popup.show()
            self._popup.raise_()
        except Exception:
            self._hide_popup()

    def _hide_popup(self) -> None:
        if self._popup.isVisible():
            self._popup.hide()

    def _insert(self, tag: str) -> None:
        if not tag:
            return
        start, end = self._token_span
        text = self.text()
        prefix = "-" if text[start:end].startswith("-") else ""
        replacement = f"{prefix}{tag} "
        new_text = text[:start] + replacement + text[end:]
        self.setText(new_text)
        self.setCursorPosition(start + len(replacement))
        self._hide_popup()
        self.setFocus(Qt.OtherFocusReason)

    def _on_item_clicked(self, item: QListWidgetItem) -> None:
        self._insert(str(item.data(Qt.UserRole) or item.text().split("    ")[0]))

    def _on_return(self) -> None:
        if self._popup.isVisible() and self._popup.currentItem() is not None:
            self._insert(
                str(self._popup.currentItem().data(Qt.UserRole) or "")
            )
            return
        self.search_requested.emit(self.text())

    # -- keyboard --------------------------------------------------------
    def keyPressEvent(self, event) -> None:
        if self._popup.isVisible():
            key = event.key()
            if key in (Qt.Key_Down, Qt.Key_Up):
                row = self._popup.currentRow()
                count = self._popup.count()
                row = (row + (1 if key == Qt.Key_Down else -1)) % max(1, count)
                self._popup.setCurrentRow(row)
                event.accept()
                return
            if key in (Qt.Key_Return, Qt.Key_Enter):
                item = self._popup.currentItem()
                if item is not None:
                    self._insert(str(item.data(Qt.UserRole) or ""))
                    event.accept()
                    return
            if key == Qt.Key_Escape:
                self._hide_popup()
                event.accept()
                return
        super().keyPressEvent(event)

    def focusOutEvent(self, event) -> None:
        QTimer.singleShot(120, self._hide_popup)
        super().focusOutEvent(event)

    def hideEvent(self, event) -> None:
        self._hide_popup()
        super().hideEvent(event)
