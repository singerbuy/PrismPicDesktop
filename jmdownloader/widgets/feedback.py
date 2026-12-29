"""Empty states, section headers and other shared page furniture."""
from __future__ import annotations

from typing import Callable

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

from ..theme import icon
from .base import icon_button, label, text_button


class SectionHeader(QWidget):
    def __init__(
        self,
        title: str,
        subtitle: str = "",
        parent: QWidget | None = None,
        *,
        icon_name: str | None = None,
    ) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        text_layout = QVBoxLayout()
        text_layout.setContentsMargins(0, 0, 0, 0)
        text_layout.setSpacing(3)
        self.title_label = label(title, "h2")
        self.subtitle_label = label(subtitle, "muted")
        if icon_name:
            badge = QLabel()
            badge.setPixmap(icon(icon_name, "#F0A060", 20).pixmap(20, 20))
            badge.setFixedSize(38, 38)
            badge.setStyleSheet(
                "background: rgba(232, 132, 60, 26); border: 1px solid rgba(232, 132, 60, 38); border-radius: 11px;"
            )
            badge.setAlignment(Qt.AlignCenter)
            layout.addWidget(badge)
        text_layout.addWidget(self.title_label)
        if subtitle:
            text_layout.addWidget(self.subtitle_label)
        layout.addLayout(text_layout)
        layout.addStretch(1)
        self._layout = layout

    def add_action(self, widget: QWidget) -> None:
        self._layout.addWidget(widget, 0, Qt.AlignVCenter)


class EmptyState(QWidget):
    action_clicked = Signal()

    def __init__(
        self,
        title: str,
        subtitle: str = "",
        icon_name: str = "search",
        action_text: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 60, 24, 60)
        layout.setSpacing(10)
        layout.setAlignment(Qt.AlignCenter)
        badge = QLabel()
        badge.setAlignment(Qt.AlignCenter)
        badge.setFixedSize(74, 74)
        badge.setPixmap(icon(icon_name, "#E8843C", 34).pixmap(34, 34))
        badge.setStyleSheet(
            "background: rgba(58, 38, 29, 9); border: 1px solid rgba(58, 38, 29, 14); border-radius: 22px;"
        )
        layout.addWidget(badge, 0, Qt.AlignHCenter)
        title_label = label(title, "h3")
        self.title_label = title_label
        title_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(title_label)
        self.subtitle_label = None
        if subtitle:
            sub = label(subtitle, "muted")
            self.subtitle_label = sub
            sub.setAlignment(Qt.AlignCenter)
            sub.setWordWrap(True)
            sub.setMaximumWidth(520)
            layout.addWidget(sub, 0, Qt.AlignHCenter)
        if action_text:
            button = text_button(action_text, "refresh", cls="soft")
            button.clicked.connect(self.action_clicked)
            layout.addSpacing(8)
            layout.addWidget(button, 0, Qt.AlignHCenter)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)


class StatBlock(QWidget):
    def __init__(self, value: str, caption: str, accent: str = "#FFFFFF", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        self.value_label = label(value, "stat")
        self.value_label.setStyleSheet(f"color: {accent}; font-size: 20px; font-weight: 700;")
        caption_label = label(caption, "dim")
        layout.addWidget(self.value_label)
        layout.addWidget(caption_label)

    def set_value(self, value: str) -> None:
        self.value_label.setText(value)


class PageHeader(QWidget):
    """Large page title with optional subtitle and right-side content."""

    def __init__(self, title: str, subtitle: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)
        text_layout = QVBoxLayout()
        text_layout.setContentsMargins(0, 0, 0, 0)
        text_layout.setSpacing(4)
        self.title = label(title, "h1")
        text_layout.addWidget(self.title)
        self.subtitle = label(subtitle, "muted")
        if subtitle:
            text_layout.addWidget(self.subtitle)
        layout.addLayout(text_layout)
        layout.addStretch(1)
        self._layout = layout

    def add_widget(self, widget: QWidget) -> None:
        self._layout.addWidget(widget, 0, Qt.AlignVCenter)


class Separator(QWidget):
    def __init__(self, height: int = 18, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedHeight(height)
