"""Visual language matching the Android PrismPic app (warm light orange)."""
from __future__ import annotations

from functools import lru_cache

from PySide6.QtCore import QByteArray, QFile, QSize, Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from . import resources_rc  # noqa: F401 - registers :/assets resources
from .config import COLORS

ACCENT = COLORS["accent"]
ACCENT_2 = COLORS["accent_second"]
PURPLE = COLORS["warning"]
GREEN = COLORS["success"]
GOLD = COLORS["warning"]
DANGER = COLORS["danger"]
TEXT_PRIMARY = COLORS["text_primary"]
TEXT_SECONDARY = COLORS["text_secondary"]
TEXT_TERTIARY = COLORS["text_tertiary"]
SURFACE = COLORS["surface"]
BG = COLORS["bg"]
DIVIDER = COLORS["divider"]

FONT_FAMILY = "Microsoft YaHei UI"
DISPLAY_FAMILY = "Microsoft YaHei UI"


def app_font(size: int = 10) -> QFont:
    font = QFont(FONT_FAMILY, size)
    font.setStyleStrategy(QFont.PreferAntialias)
    font.setHintingPreference(QFont.PreferFullHinting)
    return font


@lru_cache(maxsize=512)
def icon(name: str, color: str = TEXT_PRIMARY, size: int = 20) -> QIcon:
    """Load a bundled SVG and tint it, cached for fast list painting."""
    resource = QFile(f":/assets/icons/{name}.svg")
    if not resource.open(QFile.ReadOnly):
        return QIcon()
    data = QByteArray(resource.readAll())
    resource.close()
    renderer = QSvgRenderer(data)
    scale = 2
    pixmap = QPixmap(size * scale, size * scale)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    renderer.render(painter)
    painter.end()

    tinted = QPixmap(size * scale, size * scale)
    tinted.fill(Qt.transparent)
    painter = QPainter(tinted)
    painter.drawPixmap(0, 0, pixmap)
    painter.setCompositionMode(QPainter.CompositionMode_SourceIn)
    painter.fillRect(tinted.rect(), QColor(color))
    painter.end()
    tinted.setDevicePixelRatio(scale)
    return QIcon(tinted)


def pixmap_icon(name: str, color: str = TEXT_PRIMARY, size: int = 20) -> QPixmap:
    return icon(name, color, size).pixmap(QSize(size, size))


def rgba(color: str, alpha: float) -> str:
    c = QColor(color)
    return f"rgba({c.red()}, {c.green()}, {c.blue()}, {round(max(0.0, min(1.0, alpha)) * 255)})"


def apply_dark_titlebar(widget) -> None:
    """Force a light native title bar on Windows 10/11."""
    import ctypes
    import sys

    if sys.platform != "win32":
        return
    try:
        hwnd = int(widget.winId())
        value = ctypes.c_int(0)
        for attribute in (20, 19):
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attribute, ctypes.byref(value), ctypes.sizeof(value)
            )
    except Exception:
        pass


def check_icon_path() -> str:
    return ":/assets/icons/check.svg"


def chevron_icon_path() -> str:
    return ":/assets/icons/chevron_down.svg"


def build_stylesheet() -> str:
    check = check_icon_path()
    chevron = chevron_icon_path()
    return f"""
* {{ outline: none; }}
QWidget {{
    color: {TEXT_PRIMARY};
    font-family: "{FONT_FAMILY}";
    font-size: 13px;
}}
QMainWindow, QDialog, QWidget#Root {{ background: {BG}; }}
QWidget#Transparent {{ background: transparent; }}
QFrame#Sidebar {{
    background: {COLORS["bg_elevated"]};
    border-right: 1px solid {DIVIDER};
}}
QFrame#TopBar {{
    background: {BG};
    border-bottom: 1px solid {DIVIDER};
}}
QFrame[card="true"], QFrame[card="soft"] {{
    background: {SURFACE};
    border: 1px solid {DIVIDER};
    border-radius: 14px;
}}
QFrame#DetailHero, QFrame#LoginBanner {{
    background: {COLORS["surface_variant"]};
    border: 1px solid {DIVIDER};
    border-radius: 16px;
}}
QFrame#Toast {{
    background: {SURFACE};
    border: 1px solid {rgba(ACCENT, 0.35)};
    border-radius: 12px;
}}
QFrame#Divider, QFrame#VertDivider, QFrame#Separator {{ background: {DIVIDER}; }}
QFrame#FormatCard {{
    background: {SURFACE}; border: 1px solid {DIVIDER}; border-radius: 13px;
}}
QFrame#FormatCard:hover {{ border-color: {ACCENT_2}; }}
QFrame#FormatCard[selected="true"] {{
    background: {COLORS["accent_soft"]}; border: 1px solid {ACCENT};
}}
QFrame#TaskCard {{
    background: {SURFACE}; border: 1px solid {DIVIDER}; border-radius: 14px;
}}
QFrame#TaskCard[status="failed"] {{ border-color: {rgba(DANGER, 0.5)}; }}
QFrame#TaskCard[status="completed"] {{ border-color: {rgba(GREEN, 0.45)}; }}
QFrame#AlbumCard, QFrame#SearchResultCard, QFrame#WaterfallCard {{
    background: {SURFACE}; border: 1px solid {DIVIDER}; border-radius: 12px;
}}
QFrame#AlbumCard:hover, QFrame#SearchResultCard:hover, QFrame#WaterfallCard:hover {{
    border-color: {rgba(ACCENT, 0.55)};
}}
QFrame#AlbumCard[selected="true"] {{
    background: {COLORS["accent_soft"]}; border: 1px solid {ACCENT};
}}
QPushButton#CategoryChip {{
    background: {SURFACE}; color: {TEXT_SECONDARY};
    border: 1px solid {DIVIDER}; border-radius: 10px;
    padding: 5px 14px; font-size: 12px; min-height: 28px;
}}
QPushButton#CategoryChip:hover {{
    background: {COLORS["surface_variant"]}; color: {COLORS["accent_dark"]};
    border-color: {rgba(ACCENT, 0.45)};
}}
QPushButton#CategoryChip:checked {{
    background: {ACCENT}; color: #FFFFFF; border: 1px solid {ACCENT}; font-weight: 700;
}}
QLabel#WaterfallTitle {{
    color: {TEXT_PRIMARY}; background: transparent; font-size: 13px; font-weight: 600;
}}
QFrame#SidebarUser {{
    background: {SURFACE}; border: 1px solid {DIVIDER}; border-radius: 12px;
}}
QFrame#SidebarUser:hover {{ border-color: {ACCENT}; }}
QFrame#NavButton {{ background: transparent; border: none; border-radius: 11px; }}
QFrame#NavButton:hover {{ background: {COLORS["surface_variant"]}; }}
QFrame#NavButton[checked="true"] {{
    background: {COLORS["accent_soft"]};
    border: 1px solid {rgba(ACCENT, 0.25)};
}}
QFrame#EmptyIcon {{ color: {COLORS["surface_muted"]}; font-size: 48px; font-weight: 700; }}
QStackedWidget#PageStack, QWidget#HomeContent, QWidget#DetailPage {{ background: transparent; }}
QSplitter::handle {{ background: {DIVIDER}; }}

/* Labels */
QLabel {{ background: transparent; color: {TEXT_PRIMARY}; }}
QLabel[role="h1"] {{ font-size: 26px; font-weight: 700; color: {TEXT_PRIMARY}; }}
QLabel[role="h2"] {{ font-size: 19px; font-weight: 700; color: {TEXT_PRIMARY}; }}
QLabel[role="h3"] {{ font-size: 15px; font-weight: 600; color: {TEXT_PRIMARY}; }}
QLabel[role="heroTitle"] {{ font-size: 28px; font-weight: 700; color: {TEXT_PRIMARY}; }}
QLabel[role="muted"] {{ color: {TEXT_SECONDARY}; }}
QLabel[role="dim"] {{ color: {TEXT_TERTIARY}; font-size: 12px; }}
QLabel[role="eyebrow"] {{ color: {ACCENT}; font-size: 11px; font-weight: 700; }}
QLabel[role="accent"] {{ color: {ACCENT}; font-weight: 600; }}
QLabel[role="stat"] {{ color: {TEXT_PRIMARY}; font-size: 20px; font-weight: 700; }}
QLabel[role="tag"] {{
    background: {COLORS["surface_variant"]}; border: 1px solid {DIVIDER};
    border-radius: 8px; color: {TEXT_SECONDARY}; padding: 3px 9px; font-size: 11px;
}}
QLabel[role="badge"] {{
    background: {COLORS["accent_soft"]}; border: 1px solid {rgba(ACCENT, 0.25)};
    color: {COLORS["accent_dark"]}; border-radius: 8px; padding: 3px 8px;
    font-size: 10px; font-weight: 700;
}}
QLabel[role="rank"] {{
    background: {ACCENT}; color: #FFFFFF; border-radius: 8px;
    padding: 4px 9px; font-size: 12px; font-weight: 700;
}}

/* Inputs */
QLineEdit, QTextEdit, QPlainTextEdit, QSpinBox {{
    background: {SURFACE}; color: {TEXT_PRIMARY};
    border: 1px solid {DIVIDER}; border-radius: 10px; padding: 8px 12px;
    selection-background-color: {rgba(ACCENT, 0.25)}; selection-color: {TEXT_PRIMARY};
}}
QLineEdit:hover, QSpinBox:hover {{ border-color: {ACCENT_2}; }}
QLineEdit:focus, QTextEdit:focus, QSpinBox:focus {{ border: 1px solid {ACCENT}; }}
QLineEdit#SearchInput {{
    background: {SURFACE}; border: 1px solid {DIVIDER}; border-radius: 12px;
    padding: 8px 14px 8px 42px; font-size: 13px;
}}
QLineEdit#SearchInput:focus {{ border: 1px solid {ACCENT}; }}
QComboBox {{
    background: {SURFACE}; color: {TEXT_PRIMARY}; border: 1px solid {DIVIDER};
    border-radius: 10px; padding: 6px 10px; min-height: 30px; padding-right: 28px;
}}
QComboBox:hover {{ border-color: {ACCENT_2}; }}
QComboBox::drop-down {{ border: none; width: 26px; }}
QComboBox::down-arrow {{ image: url("{chevron}"); width: 12px; height: 12px; }}
QComboBox QAbstractItemView {{
    background: {SURFACE}; color: {TEXT_PRIMARY}; border: 1px solid {DIVIDER};
    border-radius: 10px; padding: 5px; selection-background-color: {COLORS["accent_soft"]};
    selection-color: {COLORS["accent_dark"]}; outline: 0;
}}
QSpinBox::up-button, QSpinBox::down-button {{
    width: 20px; background: {COLORS["surface_variant"]}; border: none;
}}
QSpinBox::up-arrow {{ image: url(":/assets/icons/chevron_up.svg"); width: 10px; height: 10px; }}
QSpinBox::down-arrow {{ image: url(":/assets/icons/chevron_down.svg"); width: 10px; height: 10px; }}

/* Buttons */
QPushButton {{
    background: {SURFACE}; color: {TEXT_PRIMARY}; border: 1px solid {DIVIDER};
    border-radius: 10px; padding: 8px 14px; font-weight: 500;
}}
QPushButton:hover {{ background: {COLORS["surface_variant"]}; border-color: {ACCENT_2}; }}
QPushButton:pressed {{ background: {COLORS["accent_soft"]}; }}
QPushButton:disabled {{ color: {TEXT_TERTIARY}; background: {COLORS["surface_muted"]}; }}
QPushButton[class="primary"] {{
    background: {ACCENT}; color: #FFFFFF; border: 1px solid {ACCENT}; font-weight: 700;
}}
QPushButton[class="primary"]:hover {{ background: {COLORS["accent_dark"]}; border-color: {COLORS["accent_dark"]}; }}
QPushButton[class="primary"]:disabled {{
    background: {rgba(ACCENT, 0.4)}; border-color: {rgba(ACCENT, 0.3)}; color: #FFFFFF;
}}
QPushButton[class="purple"] {{
    background: {COLORS["accent_soft"]}; border: 1px solid {rgba(ACCENT, 0.28)};
    color: {COLORS["accent_dark"]}; font-weight: 600;
}}
QPushButton[class="soft"] {{
    background: {COLORS["accent_soft"]}; color: {COLORS["accent_dark"]};
    border: 1px solid {rgba(ACCENT, 0.22)};
}}
QPushButton[class="soft"]:hover {{ background: {rgba(ACCENT, 0.16)}; }}
QPushButton[class="soft"]:disabled {{ color: {TEXT_TERTIARY}; border-color: {DIVIDER}; }}
QPushButton[class="ghost"] {{
    background: transparent; border: 1px solid transparent; color: {TEXT_SECONDARY};
}}
QPushButton[class="ghost"]:hover {{
    background: {COLORS["surface_variant"]}; border-color: {DIVIDER}; color: {TEXT_PRIMARY};
}}
QPushButton[class="ghost"]:disabled {{ color: {TEXT_TERTIARY}; }}
QPushButton[class="danger"] {{
    background: {rgba(DANGER, 0.1)}; border: 1px solid {rgba(DANGER, 0.3)}; color: {DANGER};
}}
QPushButton[class="danger"]:hover {{ background: {rgba(DANGER, 0.18)}; }}
QPushButton[class="chip"] {{
    background: {SURFACE}; color: {TEXT_SECONDARY}; border: 1px solid {DIVIDER};
    border-radius: 10px; padding: 6px 14px; font-size: 12px; min-height: 30px;
}}
QPushButton[class="chip"]:hover {{
    border-color: {rgba(ACCENT, 0.5)}; color: {COLORS["accent_dark"]};
    background: {COLORS["surface_variant"]};
}}
QPushButton[class="chip"]:checked {{
    background: {ACCENT}; border: 1px solid {ACCENT}; color: #FFFFFF; font-weight: 600;
}}
QPushButton[class="tag"] {{
    background: {COLORS["surface_variant"]}; border: 1px solid {DIVIDER};
    border-radius: 8px; color: {TEXT_SECONDARY}; padding: 3px 9px; font-size: 11px;
}}
QPushButton[class="tag"]:hover {{
    background: {COLORS["accent_soft"]}; border-color: {rgba(ACCENT, 0.35)};
    color: {COLORS["accent_dark"]};
}}
QPushButton[class="seg"] {{
    background: transparent; border: 1px solid transparent; border-radius: 8px;
    padding: 6px 13px; color: {TEXT_SECONDARY}; font-weight: 600; font-size: 12px;
}}
QPushButton[class="seg"]:hover {{ color: {TEXT_PRIMARY}; background: {COLORS["surface_variant"]}; }}
QPushButton[class="seg"]:checked {{
    background: {COLORS["accent_soft"]}; border-color: {rgba(ACCENT, 0.3)};
    color: {COLORS["accent_dark"]};
}}
QPushButton[class="link"] {{
    background: transparent; border: none; color: {COLORS["accent_dark"]};
    padding: 2px 0; text-align: left;
}}
QPushButton[class="link"]:hover {{ color: {ACCENT}; }}
QPushButton#WindowButton, QPushButton#WindowClose {{
    background: transparent; border: none; border-radius: 7px; padding: 0;
}}
QPushButton#WindowButton:hover {{ background: {COLORS["surface_variant"]}; }}
QPushButton#WindowClose:hover {{ background: {DANGER}; }}

QCheckBox {{ color: {TEXT_PRIMARY}; spacing: 8px; font-size: 12px; }}
QCheckBox::indicator {{
    width: 18px; height: 18px; border: 1.5px solid {TEXT_TERTIARY};
    border-radius: 5px; background: {SURFACE};
}}
QCheckBox::indicator:hover {{ border-color: {ACCENT}; }}
QCheckBox::indicator:checked {{
    background: {ACCENT}; border-color: {ACCENT}; image: url("{check}");
}}
QRadioButton {{ color: {TEXT_PRIMARY}; spacing: 8px; }}

/* Scroll / tables / menus */
QScrollArea {{ background: transparent; border: none; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 9px; margin: 2px 0; }}
QScrollBar::handle:vertical {{
    background: {rgba(TEXT_TERTIARY, 0.4)}; border-radius: 4px; min-height: 30px;
}}
QScrollBar::handle:vertical:hover {{ background: {rgba(ACCENT, 0.55)}; }}
QScrollBar:horizontal {{ background: transparent; height: 9px; margin: 0 2px; }}
QScrollBar::handle:horizontal {{
    background: {rgba(TEXT_TERTIARY, 0.4)}; border-radius: 4px; min-width: 30px;
}}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
QTableWidget, QTableView {{
    background: {SURFACE}; border: 1px solid {DIVIDER}; border-radius: 12px;
    gridline-color: {DIVIDER}; alternate-background-color: {COLORS["bg_elevated"]};
    selection-background-color: {COLORS["accent_soft"]}; selection-color: {TEXT_PRIMARY};
}}
QTableWidget::item {{
    border-bottom: 1px solid {DIVIDER}; padding: 6px 8px; color: {TEXT_PRIMARY};
}}
QTableWidget::item:selected {{ background: {COLORS["accent_soft"]}; color: {TEXT_PRIMARY}; }}
QHeaderView::section {{
    background: {COLORS["surface_variant"]}; color: {TEXT_SECONDARY}; border: none;
    border-bottom: 1px solid {DIVIDER}; padding: 9px 8px; font-size: 11px; font-weight: 600;
}}
QTableCornerButton::section {{ background: {COLORS["surface_variant"]}; border: none; }}
QProgressBar {{
    background: {DIVIDER}; border: none; border-radius: 4px; height: 8px; text-align: center;
}}
QProgressBar::chunk {{ background: {ACCENT}; border-radius: 4px; }}
QProgressBar[state="done"]::chunk {{ background: {GREEN}; }}
QProgressBar[state="error"]::chunk {{ background: {DANGER}; }}
QToolTip {{
    background: {SURFACE}; color: {TEXT_PRIMARY}; border: 1px solid {DIVIDER};
    border-radius: 8px; padding: 6px 9px;
}}
QMenu {{
    background: {SURFACE}; border: 1px solid {DIVIDER}; border-radius: 10px; padding: 6px;
}}
QMenu::item {{ padding: 7px 22px 7px 12px; border-radius: 6px; color: {TEXT_PRIMARY}; }}
QMenu::item:selected {{ background: {COLORS["accent_soft"]}; color: {COLORS["accent_dark"]}; }}
QMenu::separator {{ height: 1px; background: {DIVIDER}; margin: 5px 8px; }}
QSlider::groove:horizontal {{ height: 5px; border-radius: 2px; background: {DIVIDER}; }}
QSlider::sub-page:horizontal {{ background: {ACCENT}; border-radius: 2px; }}
QSlider::handle:horizontal {{
    width: 16px; height: 16px; margin: -6px 0; border-radius: 8px;
    background: {ACCENT}; border: 2px solid #FFFFFF;
}}
QListWidget, QTreeWidget {{
    background: {SURFACE}; color: {TEXT_PRIMARY}; border: 1px solid {DIVIDER}; border-radius: 10px;
}}
"""
