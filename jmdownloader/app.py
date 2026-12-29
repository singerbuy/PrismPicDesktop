"""Application bootstrap: DPI, logging, light palette, theme and main window."""
from __future__ import annotations

import ctypes
import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QIcon, QPalette
from PySide6.QtWidgets import QApplication

from .config import APP_DISPLAY_NAME, APP_NAME, APP_VERSION, COLORS, LOG_DIR, ORG_NAME, ensure_dirs
from .main_window import MainWindow
from .net.proxy import ProxyResolver, apply_qt_proxy, shared_resolver
from .service import JMService
from .settings import Settings
from .theme import app_font, build_stylesheet


def configure_logging() -> None:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    try:
        ensure_dirs()
    except Exception:
        pass
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    if not root.handlers:
        handler = None
        for path in (
            LOG_DIR / "app.log",
            Path(os.environ.get("TEMP", ".")) / "prismpic.log",
        ):
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                handler = RotatingFileHandler(
                    path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
                )
                break
            except Exception:
                handler = None
        if handler is None:
            handler = logging.NullHandler()
        handler.setFormatter(formatter)
        root.addHandler(handler)
    logging.getLogger("jmcomic").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def _configure_upstream_logging() -> None:
    try:
        from jmcomic import JmModuleConfig, jm_logger

        JmModuleConfig.disable_jm_log()
        jm_logger.handlers.clear()
        jm_logger.addHandler(logging.NullHandler())
        jm_logger.propagate = False
        jm_logger.setLevel(logging.CRITICAL)
    except Exception:
        pass


def _light_palette() -> QPalette:
    """Mirror Android's values/colors.xml light palette."""
    palette = QPalette()
    palette.setColor(QPalette.Window, QColor(COLORS["bg"]))
    palette.setColor(QPalette.WindowText, QColor(COLORS["text_primary"]))
    palette.setColor(QPalette.Base, QColor(COLORS["surface"]))
    palette.setColor(QPalette.AlternateBase, QColor(COLORS["surface_variant"]))
    palette.setColor(QPalette.ToolTipBase, QColor(COLORS["surface"]))
    palette.setColor(QPalette.ToolTipText, QColor(COLORS["text_primary"]))
    palette.setColor(QPalette.Text, QColor(COLORS["text_primary"]))
    palette.setColor(QPalette.Button, QColor(COLORS["surface"]))
    palette.setColor(QPalette.ButtonText, QColor(COLORS["text_primary"]))
    palette.setColor(QPalette.BrightText, QColor("#FFFFFF"))
    palette.setColor(QPalette.Highlight, QColor(COLORS["accent"]))
    palette.setColor(QPalette.HighlightedText, QColor("#FFFFFF"))
    palette.setColor(QPalette.Link, QColor(COLORS["accent_dark"]))
    palette.setColor(QPalette.PlaceholderText, QColor(COLORS["text_tertiary"]))
    palette.setColor(QPalette.Disabled, QPalette.Text, QColor(COLORS["text_tertiary"]))
    palette.setColor(QPalette.Disabled, QPalette.ButtonText, QColor(COLORS["text_tertiary"]))
    return palette


def _install_exception_hook() -> None:
    def hook(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            return
        logging.getLogger("uncaught").error(
            "unhandled exception", exc_info=(exc_type, exc_value, exc_tb)
        )

    sys.excepthook = hook


def _set_windows_app_id() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "PrismPic.Desktop.1"
        )
    except Exception:
        pass


def main() -> int:
    os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")
    os.environ.setdefault("QT_AUTO_SCREEN_SCALE_FACTOR", "1")
    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    # Required by QtWebEngine when the embedded verification window is opened
    # lazily after QApplication has already been created.
    QApplication.setAttribute(Qt.AA_ShareOpenGLContexts, True)
    _set_windows_app_id()
    configure_logging()
    _install_exception_hook()

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_DISPLAY_NAME)
    app.setOrganizationName(ORG_NAME)
    app.setApplicationVersion(APP_VERSION)
    app.setStyle("Fusion")
    app.setPalette(_light_palette())
    app.setFont(app_font(10))
    app.setStyleSheet(build_stylesheet())
    app.setWindowIcon(QIcon(":/assets/icon.png"))

    _configure_upstream_logging()

    settings = Settings()
    resolver: ProxyResolver = shared_resolver(settings)
    try:
        apply_qt_proxy(resolver.config())
    except Exception:
        pass
    service = JMService(settings=settings, proxy=resolver)
    # Load the Chinese tag dictionary once for the whole application (home,
    # detail, search, gallery, cosplay and viewer all share this store).
    from .gallery.tags_cn import shared_tag_store

    shared_tag_store(settings).ensure_loaded(background=True)
    window = MainWindow(service, settings)
    window.show()

    if "--smoke-test" in sys.argv:
        try:
            from .gallery.browser import webengine_available

            logging.getLogger(__name__).info(
                "smoke: gallery webengine available = %s", webengine_available()
            )
        except Exception:
            pass
        try:
            from .widgets.viewer import MULTIMEDIA_AVAILABLE

            logging.getLogger(__name__).info(
                "smoke: gallery video multimedia available = %s",
                MULTIMEDIA_AVAILABLE,
            )
        except Exception:
            pass
        import tempfile

        target = os.environ.get(
            "PRISMPIC_SMOKE_PATH", str(Path(tempfile.gettempdir()) / "prismpic_smoke.png")
        )

        def capture() -> None:
            try:
                window.grab().save(target)
                logging.getLogger(__name__).info("smoke screenshot: %s", target)
            except Exception:
                logging.getLogger(__name__).exception("smoke screenshot failed")
            QTimer.singleShot(120, window.close)

        delay = int(os.environ.get("PRISMPIC_SMOKE_DELAY", "6000") or 6000)
        QTimer.singleShot(delay, capture)

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
