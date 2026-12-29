"""Update notice dialog with optional direct portable-package download."""
from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import QThread, Qt, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..config import APP_VERSION
from ..theme import apply_dark_titlebar, icon
from ..updater import ReleaseInfo, download_asset
from .base import label, text_button

log = logging.getLogger(__name__)


def _format_size(size: int) -> str:
    if not size or size <= 0:
        return ""
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return ""


class AssetDownloadThread(QThread):
    progress = Signal(int, int, int)
    finished_ok = Signal(str)
    failed = Signal(str)

    def __init__(self, url: str, destination: Path, settings=None, proxy=None) -> None:
        super().__init__()
        self.url = url
        self.destination = destination
        self.settings = settings
        self.proxy = proxy
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:
        try:
            def report(percent: int, done: int, total: int) -> None:
                if not self._cancel:
                    self.progress.emit(percent, done, total)

            path = download_asset(
                self.url,
                self.destination,
                settings=self.settings,
                proxy=self.proxy,
                progress=report,
            )
            if not self._cancel:
                self.finished_ok.emit(str(path))
        except Exception as exc:
            if not self._cancel:
                self.failed.emit(str(exc)[:200])


class UpdateDialog(QDialog):
    """Light-theme dialog shown when a newer GitHub Release is available."""

    def __init__(
        self,
        release: ReleaseInfo,
        *,
        settings=None,
        proxy=None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.release = release
        self.settings = settings
        self.proxy = proxy
        self.skipped = False
        self._download_thread: AssetDownloadThread | None = None
        self._saved_path: str = ""
        self.setWindowTitle("发现新版本")
        self.setModal(True)
        self.setFixedWidth(540)
        self.setMinimumHeight(340)
        self.setMaximumHeight(680)
        self.setWindowIcon(icon("sparkles", "#E8843C", 24))
        self._build()
        apply_dark_titlebar(self)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        apply_dark_titlebar(self)

    def closeEvent(self, event) -> None:
        if self._download_thread is not None and self._download_thread.isRunning():
            self._download_thread.cancel()
            self._download_thread.wait(1500)
        super().closeEvent(event)

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(26, 24, 26, 22)
        root.setSpacing(12)

        head = QHBoxLayout()
        head.setSpacing(12)
        badge = QLabel()
        badge.setFixedSize(44, 44)
        badge.setAlignment(Qt.AlignCenter)
        badge.setPixmap(icon("sparkles", "#E8843C", 22).pixmap(22, 22))
        badge.setStyleSheet(
            "background: #FFF3EA; border: 1px solid #F0E2D8; border-radius: 12px;"
        )
        head.addWidget(badge)
        col = QVBoxLayout()
        col.setSpacing(2)
        col.addWidget(label("发现新版本", "h2"))
        col.addWidget(label(self.release.title or f"v{self.release.version}", "muted"))
        head.addLayout(col, 1)
        root.addLayout(head)

        version_row = QLabel(
            f"当前版本 v{APP_VERSION}  →  最新版本 v{self.release.version}"
        )
        version_row.setStyleSheet(
            "color: #3A261D; font-size: 13px; font-weight: 600; "
            "background: #FFF3EA; border: 1px solid #F0E2D8; "
            "border-radius: 10px; padding: 10px 12px;"
        )
        root.addWidget(version_row)

        notes = self.release.notes[:4000] or "暂无更新说明。"
        notes_box = QScrollArea()
        notes_box.setWidgetResizable(True)
        notes_box.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        notes_box.setMaximumHeight(210)
        notes_box.setStyleSheet(
            "QScrollArea { border: 1px solid #F0E2D8; border-radius: 10px; background: #FFFFFF; }"
        )
        notes_inner = QWidget()
        nl = QVBoxLayout(notes_inner)
        nl.setContentsMargins(12, 10, 12, 10)
        nl.addWidget(label("更新内容", "h3"))
        body = label(notes, "muted", wrap=True)
        body.setTextInteractionFlags(Qt.TextSelectableByMouse)
        nl.addWidget(body)
        nl.addStretch(1)
        notes_box.setWidget(notes_inner)
        root.addWidget(notes_box)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(False)
        self.progress_bar.setFixedHeight(8)
        self.progress_bar.setTextVisible(False)
        root.addWidget(self.progress_bar)

        self.status_label = label("", "dim")
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.download_btn = text_button("下载绿色安装包", "download", cls="primary")
        self.page_btn = text_button("打开发布页", "external", cls="soft")
        self.skip_btn = text_button("跳过此版本", "check", cls="ghost")
        self.later_btn = text_button("稍后", "close", cls="ghost")
        asset = self.release.portable_asset()
        if asset is not None:
            size_text = f"（{_format_size(asset.size)}）" if asset.size else ""
            self.download_btn.setToolTip(f"{asset.name}{size_text}")
            self.download_btn.clicked.connect(self._start_download)
            actions.addWidget(self.download_btn)
        else:
            self.download_btn.hide()
        self.page_btn.clicked.connect(self._open_release_page)
        self.skip_btn.clicked.connect(self._skip)
        self.later_btn.clicked.connect(self.reject)
        actions.addWidget(self.page_btn)
        actions.addWidget(self.skip_btn)
        actions.addStretch(1)
        actions.addWidget(self.later_btn)
        root.addLayout(actions)

    def _open_release_page(self) -> None:
        QDesktopServices.openUrl(self.release.page_url)

    def _skip(self) -> None:
        self.skipped = True
        self.accept()

    def _start_download(self) -> None:
        asset = self.release.portable_asset()
        if asset is None or self._download_thread is not None:
            return
        default_dir = str(Path.home() / "Downloads")
        target, _ = QFileDialog.getSaveFileName(
            self, "保存绿色安装包", str(Path(default_dir) / asset.name), "ZIP 压缩包 (*.zip)"
        )
        if not target:
            return
        if not target.lower().endswith(".zip"):
            target += ".zip"
        self.download_btn.setEnabled(False)
        self.page_btn.setEnabled(False)
        self.progress_bar.setVisible(True)
        self.status_label.setText(f"正在下载 {asset.name} …")
        thread = AssetDownloadThread(asset.url, Path(target), self.settings, self.proxy)
        thread.progress.connect(self._on_progress)
        thread.finished_ok.connect(self._on_finished)
        thread.failed.connect(self._on_failed)
        self._download_thread = thread
        thread.start()

    def _on_progress(self, percent: int, done: int, total: int) -> None:
        self.progress_bar.setValue(max(0, min(100, percent)))
        size = f"{_format_size(done)} / {_format_size(total)}" if total else _format_size(done)
        self.status_label.setText(f"正在下载… {percent}% · {size}")

    def _on_finished(self, path: str) -> None:
        self._saved_path = path
        self._download_thread = None
        self.progress_bar.setValue(100)
        self.status_label.setText(f"下载完成：{path}")
        self.download_btn.setText("打开所在文件夹")
        self.download_btn.setEnabled(True)
        try:
            self.download_btn.clicked.disconnect()
        except Exception:
            pass
        self.download_btn.clicked.connect(
            lambda: QDesktopServices.openUrl(f"file:///{Path(path).parent.as_posix()}")
        )
        self.page_btn.setEnabled(True)

    def _on_failed(self, message: str) -> None:
        self._download_thread = None
        self.progress_bar.setVisible(False)
        self.status_label.setText(f"下载失败：{message}。可点击「打开发布页」手动下载。")
        self.download_btn.setEnabled(True)
        self.page_btn.setEnabled(True)
