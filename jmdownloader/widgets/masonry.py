"""A true masonry (shortest-column) layout for the gallery waterfall.

Besides the normal full pass (``setGeometry`` / ``heightForWidth``), the layout
records which column each widget landed in.  When a thumbnail arrives and the
card only changes its own height, the gallery page asks for a **column-local**
reposition (``relayout_columns``) instead of reflowing every card on the page.
"""
from __future__ import annotations

from PySide6.QtCore import QMargins, QRect, QSize, Qt
from PySide6.QtWidgets import QLayout, QLayoutItem, QWidget, QWidgetItem


class MasonryLayout(QLayout):
    """Place each card in the currently shortest column.

    Cards expose ``height_for_width(width)`` (and optionally
    ``prepare_card_width(width)``) so the layout can size them without a
    second layout pass.  ``columns=0`` derives the column count from
    ``min_column_width`` and the available width.
    """

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        columns: int = 0,
        min_column_width: int = 240,
        h_spacing: int = 14,
        v_spacing: int = 14,
        margin: int = 0,
    ) -> None:
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._columns = max(0, int(columns))
        self._min_column_width = max(120, int(min_column_width))
        self._h_spacing = max(0, int(h_spacing))
        self._v_spacing = max(0, int(v_spacing))
        self._slot_columns: dict[QWidget, int] = {}
        self._last_rect = QRect()
        self._last_column_width = 0
        self._last_column_count = 0
        self.setContentsMargins(QMargins(margin, margin, margin, margin))

    def __del__(self) -> None:  # pragma: no cover - Qt ownership helper
        # During interpreter shutdown Qt may already have destroyed the C++ QLayout
        # and its QWidgetItems.  Accessing item.widget() on such a wrapper can
        # trigger a native heap-corruption crash, so only release Python references
        # here; Qt owns the lifetime of the layout items themselves.
        self._items = []
        self._slot_columns = {}

    # -- QLayout ---------------------------------------------------------
    def addItem(self, item: QLayoutItem) -> None:
        self._items.append(item)

    def addWidget(self, widget: QWidget) -> None:
        parent = self.parentWidget()
        if parent is not None and widget.parent() is not parent:
            widget.setParent(parent)
        self._items.append(QWidgetItem(widget))
        widget.show()
        self.invalidate()

    def addWidgets(self, widgets: list[QWidget]) -> None:
        """Add a batch of cards with a single layout invalidation."""
        parent = self.parentWidget()
        added = False
        for widget in widgets:
            if parent is not None and widget.parent() is not parent:
                widget.setParent(parent)
            self._items.append(QWidgetItem(widget))
            widget.show()
            added = True
        if added:
            self.invalidate()

    def removeWidget(self, widget: QWidget) -> None:
        for index, item in enumerate(list(self._items)):
            if item.widget() is widget:
                self._items.pop(index)
                self._slot_columns.pop(widget, None)
                widget.setParent(None)
                self.invalidate()
                return

    def clear(self) -> None:
        self._items.clear()
        self._slot_columns.clear()
        self.invalidate()

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._items):
            item = self._items.pop(index)
            widget = item.widget()
            if widget is not None:
                self._slot_columns.pop(widget, None)
            self.invalidate()
            return item
        return None

    def expandingDirections(self) -> Qt.Orientations:
        return Qt.Orientations(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._do_layout(QRect(0, 0, int(width), 0), apply=False)

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._do_layout(rect, apply=True)

    def sizeHint(self) -> QSize:
        return QSize(self._min_column_width, 240)

    def minimumSize(self) -> QSize:
        # Do not advertise min_column_width * columns here: a fixed 6-column
        # choice on a narrow window would otherwise force the content wider
        # than the viewport and clip the last column.
        margins = self.contentsMargins()
        return QSize(
            margins.left() + margins.right(),
            120 + margins.top() + margins.bottom(),
        )

    # -- public ----------------------------------------------------------
    def set_columns(self, columns: int) -> None:
        columns = max(0, int(columns))
        if columns == self._columns:
            return
        self._columns = columns
        self.invalidate()

    def columns(self) -> int:
        return self._columns

    def set_min_column_width(self, width: int) -> None:
        width = max(120, int(width))
        if width == self._min_column_width:
            return
        self._min_column_width = width
        self.invalidate()

    def column_count(self, width: int | None = None) -> int:
        if self._columns > 0:
            return self._columns
        if width is None:
            width = self.geometry().width()
        margins = self.contentsMargins()
        available = max(1, int(width) - margins.left() - margins.right())
        gap = self._h_spacing
        count = (available + gap) // (self._min_column_width + gap)
        return max(2, min(8, int(count)))

    def widgets(self) -> list[QWidget]:
        result: list[QWidget] = []
        for item in self._items:
            widget = item.widget()
            if widget is not None:
                result.append(widget)
        return result

    def columns_for(self, widgets) -> set[int]:
        """Return the columns currently occupied by ``widgets``."""
        result: set[int] = set()
        for widget in widgets:
            column = self._slot_columns.get(widget)
            if column is not None:
                result.add(column)
        return result

    def relayout_columns(self, columns: set[int]) -> int:
        """Reposition only ``columns`` and return the new content height.

        Card order/assignment is kept stable, no ``prepare_card_width`` call is
        made and geometry is only written when it actually changed.  Used when
        a single thumbnail updates its card's aspect ratio.
        """
        rect = self._last_rect
        if (
            not columns
            or not self._slot_columns
            or not rect.isValid()
            or self._last_column_width <= 0
        ):
            return self.heightForWidth(self.geometry().width())

        margins = self.contentsMargins()
        left = rect.x() + margins.left()
        top = rect.y() + margins.top()
        column_width = self._last_column_width
        column_count = max(1, self._last_column_count)
        gap = self._h_spacing

        bottoms = [top] * column_count
        for item in self._items:
            widget = item.widget()
            if widget is None or widget.isHidden():
                continue
            column = self._slot_columns.get(widget)
            if column is None or column not in columns or column >= column_count:
                continue
            measure = getattr(widget, "height_for_width", None)
            if callable(measure):
                height = max(1, int(measure(column_width)))
            else:
                height = max(1, item.sizeHint().height())
            target = QRect(
                left + column * (column_width + gap),
                bottoms[column],
                column_width,
                height,
            )
            if widget.geometry() != target:
                widget.setGeometry(target)
            bottoms[column] += height + self._v_spacing

        for index in range(column_count):
            if index in columns:
                bottoms[index] = max(top, bottoms[index] - self._v_spacing)
            else:
                previous = self._visible_bottom(index)
                bottoms[index] = max(top, previous)
        bottom = max(bottoms) if bottoms else top
        return max(0, bottom - rect.y() + margins.bottom())

    def _visible_bottom(self, column: int) -> int:
        """Bottom of the last laid-out widget in an untouched column."""
        bottom = 0
        for widget, widget_column in self._slot_columns.items():
            if widget_column != column:
                continue
            if widget.isHidden():
                continue
            geometry = widget.geometry()
            bottom = max(bottom, geometry.y() + geometry.height())
        return bottom

    # -- layout ----------------------------------------------------------
    def _visible_items(self) -> list[QLayoutItem]:
        result: list[QLayoutItem] = []
        for item in self._items:
            widget = item.widget()
            if widget is None or widget.isHidden():
                continue
            result.append(item)
        return result

    def _do_layout(self, rect: QRect, *, apply: bool) -> int:
        margins = self.contentsMargins()
        left = rect.x() + margins.left()
        top = rect.y() + margins.top()
        available = max(
            1, rect.width() - margins.left() - margins.right()
        )
        items = self._visible_items()
        if not items:
            return margins.top() + margins.bottom()

        columns = self.column_count(rect.width())
        gap = self._h_spacing
        column_width = max(1, (available - gap * (columns - 1)) // columns)
        heights = [top] * columns

        previous_width = self._last_column_width
        if apply:
            self._last_rect = QRect(rect)
            self._last_column_width = column_width
            self._last_column_count = columns
            self._slot_columns = {}

        for item in items:
            widget = item.widget()
            if widget is None:
                continue
            column = min(range(columns), key=lambda index: heights[index])
            if apply:
                # Only prepare newly added cards (or all cards when the column
                # width actually changed); repeated full passes stay O(N) with
                # trivial work instead of re-measuring every title.
                if column_width != previous_width or getattr(widget, "_prepared_width", None) != column_width:
                    prepare = getattr(widget, "prepare_card_width", None)
                    if callable(prepare):
                        prepare(column_width)
                    widget._prepared_width = column_width
                self._slot_columns[widget] = column
            measure = getattr(widget, "height_for_width", None)
            if callable(measure):
                height = max(1, int(measure(column_width)))
            else:
                height = max(1, item.sizeHint().height())
            if apply:
                target = QRect(
                    left + column * (column_width + gap),
                    heights[column],
                    column_width,
                    height,
                )
                # Avoid needless repaints when a full pass recomputes the same
                # geometry after a targeted column update.
                if widget.geometry() != target:
                    item.setGeometry(target)
            heights[column] += height + self._v_spacing

        bottom = max(heights) - self._v_spacing
        return max(0, bottom - rect.y() + margins.bottom())
