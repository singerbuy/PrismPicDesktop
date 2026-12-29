"""Responsive layouts: a wrapping flow layout and a fixed-column grid."""
from __future__ import annotations

from PySide6.QtCore import QMargins, QPoint, QRect, QSize, Qt
from PySide6.QtWidgets import QLayout, QLayoutItem, QWidget, QWidgetItem


class GridColumnsLayout(QLayout):
    """A responsive grid with a fixed number of equal-width columns.

    Cards share the available width evenly; each card decides its own height
    for the resulting cell width via an optional ``height_for_width`` method.
    """

    def __init__(
        self,
        parent: QWidget | None = None,
        columns: int = 3,
        margin: int = 0,
        h_spacing: int = 16,
        v_spacing: int = 16,
        min_cell_width: int = 240,
    ):
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._columns = max(1, int(columns))
        self._h_spacing = h_spacing
        self._v_spacing = v_spacing
        self._min_cell_width = min_cell_width
        self.setContentsMargins(QMargins(margin, margin, margin, margin))

    def __del__(self):
        # Release Python references only; Qt may already have destroyed the
        # C++ layout and its items during interpreter shutdown.
        self._items = []

    def addItem(self, item: QLayoutItem) -> None:
        self._items.append(item)

    def addWidget(self, widget: QWidget) -> None:
        parent = self.parentWidget()
        if parent is not None and widget.parent() is not parent:
            widget.setParent(parent)
        self.addItem(QWidgetItem(widget))
        widget.show()

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self) -> Qt.Orientations:
        return Qt.Orientations(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._do_layout(QRect(0, 0, width, 0), test_only=True)

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self) -> QSize:
        return self.minimumSize()

    def minimumSize(self) -> QSize:
        margins = self.contentsMargins()
        width = (
            self._min_cell_width * self._columns
            + self._h_spacing * (self._columns - 1)
            + margins.left()
            + margins.right()
        )
        return QSize(width, 240)

    def _visible_items(self) -> list[QLayoutItem]:
        items: list[QLayoutItem] = []
        for item in self._items:
            widget = item.widget()
            if widget is None or widget.isHidden():
                continue
            items.append(item)
        return items

    def _cell_width(self, available: int) -> int:
        gaps = self._h_spacing * (self._columns - 1)
        width = (available - gaps) // self._columns
        return max(1, width)

    def _do_layout(self, rect: QRect, test_only: bool) -> int:
        margins = self.contentsMargins()
        effective = rect.adjusted(
            margins.left(), margins.top(), -margins.right(), -margins.bottom()
        )
        items = self._visible_items()
        if not items:
            return margins.top() + margins.bottom()

        columns = self._columns
        cell_width = self._cell_width(effective.width())
        x0, y = effective.x(), effective.y()
        index = 0
        while index < len(items):
            row = items[index : index + columns]
            heights: list[int] = []
            for item in row:
                widget = item.widget()
                prepare = getattr(widget, "prepare_card_width", None)
                if callable(prepare) and not test_only:
                    prepare(cell_width)
                measure = getattr(widget, "height_for_width", None)
                if callable(measure):
                    heights.append(max(1, int(measure(cell_width))))
                else:
                    heights.append(item.sizeHint().height())
            row_height = max(heights) if heights else 0
            if not test_only:
                for column, item in enumerate(row):
                    item.setGeometry(
                        QRect(
                            x0 + column * (cell_width + self._h_spacing),
                            y,
                            cell_width,
                            row_height,
                        )
                    )
            y += row_height + self._v_spacing
            index += columns
        return y - self._v_spacing - rect.y() + margins.bottom()


class FlowLayout(QLayout):
    """A responsive wrapping layout (Qt's classic FlowLayout, tuned)."""

    def __init__(self, parent: QWidget | None = None, margin: int = 0, h_spacing: int = 16, v_spacing: int = 16):
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._h_spacing = h_spacing
        self._v_spacing = v_spacing
        self.setContentsMargins(QMargins(margin, margin, margin, margin))

    def __del__(self):
        # Release Python references only; Qt may already have destroyed the
        # C++ layout and its items during interpreter shutdown.
        self._items = []

    def addItem(self, item: QLayoutItem) -> None:
        self._items.append(item)

    def addWidget(self, widget: QWidget) -> None:
        parent = self.parentWidget()
        if parent is not None and widget.parent() is not parent:
            widget.setParent(parent)
        self.addItem(QWidgetItem(widget))
        widget.show()

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self) -> Qt.Orientations:
        return Qt.Orientations(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._do_layout(QRect(0, 0, width, 0), test_only=True)

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self) -> QSize:
        return self.minimumSize()

    def minimumSize(self) -> QSize:
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        size += QSize(margins.left() + margins.right(), margins.top() + margins.bottom())
        return size

    def _do_layout(self, rect: QRect, test_only: bool) -> int:
        margins = self.contentsMargins()
        effective = rect.adjusted(margins.left(), margins.top(), -margins.right(), -margins.bottom())
        x, y = effective.x(), effective.y()
        line_height = 0
        for item in self._items:
            widget = item.widget()
            if widget is not None and widget.isHidden():
                continue
            space_x = self._h_spacing
            space_y = self._v_spacing
            width = item.sizeHint().width()
            if x + width > effective.right() + 1 and line_height > 0:
                x = effective.x()
                y = y + line_height + space_y
                line_height = 0
            if not test_only:
                item.setGeometry(QRect(QPoint(x, y), item.sizeHint()))
            x += width + space_x
            line_height = max(line_height, item.sizeHint().height())
        return y + line_height - rect.y() + margins.bottom()
