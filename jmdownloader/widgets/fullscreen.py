"""Small shared helper for immersive reader/viewer chrome."""
from __future__ import annotations

from PySide6.QtWidgets import QWidget


class FullscreenChrome:
    """Hide local top/bottom widgets and restore their exact prior state."""

    def __init__(self, *widgets: QWidget) -> None:
        self._widgets = tuple(widget for widget in widgets if widget is not None)
        self._saved: dict[QWidget, bool] = {}

    @property
    def active(self) -> bool:
        return bool(self._saved)

    def enter(self) -> None:
        self._saved = {
            widget: widget.isVisible() for widget in self._widgets
        }
        for widget in self._widgets:
            widget.hide()

    def exit(self) -> None:
        if not self._saved:
            return
        for widget, visible in self._saved.items():
            widget.setVisible(bool(visible))
        self._saved.clear()

    def reset(self) -> None:
        """Restore any hidden chrome without requiring an active state."""
        self.exit()
