"""Download queue and history page."""
from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..config import FORMATS, STATUS_TEXT
from ..context import AppContext
from ..download import DownloadJob, format_size, format_speed
from ..theme import ACCENT, GOLD, GREEN, icon, rgba
from ..widgets.base import icon_button, label, text_button
from ..widgets.feedback import PageHeader
from ..widgets.dialogs import ConfirmDialog


FORMAT_COLORS = {"zip": GOLD, "pdf": "#D9534F", "images": GREEN}
STATUS_COLORS = {
    "queued": "#8C6B5A",
    "fetching": "#E8843C",
    "downloading": "#E8843C",
    "packaging": GOLD,
    "completed": GREEN,
    "skipped": GREEN,
    "failed": "#D9534F",
    "cancelled": "#8C6B5A",
}


class SummaryCard(QFrame):
    def __init__(self, caption: str, value: str, accent: str, icon_name: str, parent=None) -> None:
        super().__init__(parent)
        self.setProperty("card", "soft")
        self.setMinimumWidth(160)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(12)
        ic = QLabel()
        ic.setFixedSize(38, 38)
        ic.setPixmap(icon(icon_name, accent, 18).pixmap(18, 18))
        ic.setAlignment(Qt.AlignCenter)
        ic.setStyleSheet(
            f"background: {rgba(accent, 0.10)}; border: 1px solid {rgba(accent, 0.17)}; border-radius: 11px;"
        )
        layout.addWidget(ic)
        col = QVBoxLayout()
        col.setSpacing(0)
        self.value_label = label(value, "stat")
        self.value_label.setStyleSheet(f"font-size: 19px; font-weight: 700; color: {accent};")
        col.addWidget(self.value_label)
        col.addWidget(label(caption, "dim"))
        layout.addLayout(col)


class TaskCard(QFrame):
    def __init__(self, page: "DownloadsPage", job: DownloadJob, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.page = page
        self.job = job
        self.setObjectName("TaskCard")
        self.setMinimumHeight(126)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 13, 16, 13)
        layout.setSpacing(8)

        top = QHBoxLayout()
        top.setSpacing(9)
        self.fmt_badge = QLabel(job.format_name)
        self.fmt_badge.setFixedHeight(24)
        self.fmt_badge.setAlignment(Qt.AlignCenter)
        color = FORMAT_COLORS.get(job.fmt, ACCENT)
        self.fmt_badge.setStyleSheet(
            f"background: {rgba(color, 0.11)}; border: 1px solid {rgba(color, 0.20)}; color: {color};"
            "border-radius: 7px; padding: 0 8px; font-size: 10px; font-weight: 700;"
        )
        top.addWidget(self.fmt_badge)
        self.title = label(job.chapter.label, "h3")
        self.title.setStyleSheet("font-size: 14px; font-weight: 600;")
        top.addWidget(self.title, 1)
        self.status_badge = QLabel(job.status_text)
        self.status_badge.setAlignment(Qt.AlignCenter)
        self.status_badge.setFixedHeight(24)
        top.addWidget(self.status_badge)
        self.cancel_btn = icon_button("close", "取消任务", size=14, button_size=28)
        self.cancel_btn.clicked.connect(lambda: self.page.ctx.downloads.cancel(self.job.id))
        self.retry_btn = icon_button("refresh", "重试", size=14, button_size=28)
        self.retry_btn.clicked.connect(lambda: self.page.ctx.downloads.retry(self.job.id))
        self.open_btn = icon_button("folder", "打开文件夹", size=14, button_size=28)
        self.open_btn.clicked.connect(lambda: self.page.ctx.downloads.open_job(self.job.id))
        top.addWidget(self.cancel_btn)
        top.addWidget(self.retry_btn)
        top.addWidget(self.open_btn)
        layout.addLayout(top)

        self.subtitle = label(f"{job.album_title}  ·  JM{job.album_id}", "dim")
        self.subtitle.setStyleSheet("font-size: 11px;")
        layout.addWidget(self.subtitle)

        progress_row = QHBoxLayout()
        progress_row.setSpacing(10)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(7)
        progress_row.addWidget(self.progress, 1)
        self.percent = label("0%", "dim")
        self.percent.setFixedWidth(40)
        self.percent.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        progress_row.addWidget(self.percent)
        layout.addLayout(progress_row)

        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        self.message = label("", "muted")
        self.message.setStyleSheet("font-size: 11px;")
        bottom.addWidget(self.message, 1)
        self.size_label = label("", "dim")
        bottom.addWidget(self.size_label)
        layout.addLayout(bottom)
        self.update_job(job)

    def update_job(self, job: DownloadJob) -> None:
        self.job = job
        self.progress.setValue(job.progress)
        self.percent.setText(f"{job.progress}%")
        self.title.setText(job.chapter.label)
        self.subtitle.setText(f"{job.album_title}  ·  JM{job.album_id}")
        self.message.setText(job.error or job.message)
        if job.error:
            self.message.setStyleSheet("font-size: 11px; color: #D9534F;")
        else:
            self.message.setStyleSheet("font-size: 11px; color: #8C6B5A;")
        parts = []
        if job.pages_total:
            parts.append(f"{job.pages_done}/{job.pages_total} 页")
        if job.bytes:
            parts.append(format_size(job.bytes))
        if job.status == "downloading" and job.speed:
            parts.append(format_speed(job.speed))
        self.size_label.setText("  ·  ".join(parts))
        color = STATUS_COLORS.get(job.status, "#8C6B5A")
        self.status_badge.setText(job.status_text)
        self.status_badge.setStyleSheet(
            f"background: {rgba(color, 0.09)}; border: 1px solid {rgba(color, 0.18)}; color: {color};"
            "border-radius: 7px; padding: 0 8px; font-size: 10px; font-weight: 700;"
        )
        self.setProperty("status", job.status)
        self.style().unpolish(self)
        self.style().polish(self)
        state = "done" if job.status in ("completed", "skipped") else ("error" if job.status == "failed" else "")
        self.progress.setProperty("state", state)
        self.progress.style().unpolish(self.progress)
        self.progress.style().polish(self.progress)
        active = job.status in ("queued", "fetching", "downloading", "packaging")
        can_retry = job.status in ("failed", "cancelled")
        finished = job.status in ("completed", "skipped", "failed", "cancelled")
        self.cancel_btn.setVisible(active)
        self.retry_btn.setVisible(can_retry)
        self.open_btn.setVisible(bool(job.output_path) and job.status in ("completed", "skipped"))


class HistoryRow(QFrame):
    def __init__(self, record: dict, parent=None) -> None:
        super().__init__(parent)
        self.record = record
        self.setProperty("card", "soft")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 10, 12, 10)
        layout.setSpacing(10)
        fmt = str(record.get("format") or "zip")
        color = FORMAT_COLORS.get(fmt, ACCENT)
        badge = QLabel(FORMATS.get(fmt, {}).get("short", fmt.upper()))
        badge.setFixedSize(46, 24)
        badge.setAlignment(Qt.AlignCenter)
        badge.setStyleSheet(
            f"background: {rgba(color, 0.09)}; border: 1px solid {rgba(color, 0.19)}; color: {color};"
            "border-radius: 6px; font-size: 10px; font-weight: 700;"
        )
        layout.addWidget(badge)
        col = QVBoxLayout()
        col.setSpacing(1)
        title = label(str(record.get("chapter_label") or record.get("chapter_name") or "章节"), "h3")
        title.setStyleSheet("font-size: 13px;")
        path = str(record.get("output_path") or "")
        meta = label(
            f"{record.get('album_title', '')}  ·  {format_size(record.get('size', 0))}  ·  "
            + _format_time(record.get("finished_at", 0)),
            "dim",
        )
        meta.setToolTip(path)
        col.addWidget(title)
        col.addWidget(meta)
        layout.addLayout(col, 1)
        open_btn = icon_button("folder", "打开所在文件夹", size=14, button_size=30)
        open_btn.clicked.connect(lambda: self._open(path))
        layout.addWidget(open_btn)

    def _open(self, path: str) -> None:
        target = Path(path) if path else None
        if target and target.is_file():
            target = target.parent
        if target and target.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))


def _format_time(timestamp) -> str:
    try:
        return datetime.fromtimestamp(float(timestamp)).strftime("%m-%d %H:%M")
    except Exception:
        return ""


class DownloadsPage(QWidget):
    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.cards: dict[str, TaskCard] = {}
        self._hidden_jobs = 0
        self.MAX_VISIBLE = 60
        self._build()
        self._connect_manager()
        for job in reversed(list(ctx.downloads.jobs.values())):
            self._add_card(job)
        self._refresh_stats()
        self._refresh_history()
        self._update_empty()

    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(30, 24, 30, 22)
        outer.setSpacing(14)
        header = PageHeader("下载中心", "查看章节下载进度，管理队列与已完成的文件")
        self.header = header
        self.cancel_all_btn = text_button("全部取消", "stop", cls="ghost")
        self.cancel_all_btn.clicked.connect(self._cancel_all)
        self.clear_btn = text_button("清除已结束", "trash", cls="ghost")
        self.clear_btn.clicked.connect(self._clear_finished)
        self.open_dir_btn = text_button("打开下载目录", "folder", cls="soft")
        self.open_dir_btn.clicked.connect(self._open_download_dir)
        header.add_widget(self.cancel_all_btn)
        header.add_widget(self.clear_btn)
        header.add_widget(self.open_dir_btn)
        outer.addWidget(header)

        stats = QHBoxLayout()
        stats.setSpacing(12)
        self.stat_active = SummaryCard("进行中", "0", "#E8843C", "download")
        self.stat_done = SummaryCard("已完成", "0", GREEN, "check")
        self.stat_failed = SummaryCard("失败", "0", "#D9534F", "info")
        self.stat_size = SummaryCard("累计下载", "0 B", GOLD, "folder")
        for card in (self.stat_active, self.stat_done, self.stat_failed, self.stat_size):
            stats.addWidget(card)
        stats.addStretch(1)
        outer.addLayout(stats)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        content = QWidget()
        self.content_layout = QVBoxLayout(content)
        self.content_layout.setContentsMargins(0, 2, 0, 20)
        self.content_layout.setSpacing(10)

        self.empty_state = QWidget()
        empty_layout = QVBoxLayout(self.empty_state)
        empty_layout.setContentsMargins(20, 70, 20, 70)
        empty_layout.setAlignment(Qt.AlignCenter)
        empty_layout.setSpacing(10)
        icon_label = QLabel()
        icon_label.setFixedSize(78, 78)
        icon_label.setPixmap(icon("download", "#E8843C", 34).pixmap(34, 34))
        icon_label.setAlignment(Qt.AlignCenter)
        icon_label.setStyleSheet(
            "background: rgba(58, 38, 29, 9); border: 1px solid rgba(58, 38, 29, 15); border-radius: 23px;"
        )
        empty_layout.addWidget(icon_label, 0, Qt.AlignHCenter)
        empty_layout.addWidget(label("暂无下载任务", "h2"), 0, Qt.AlignHCenter)
        empty_layout.addWidget(
            label("在搜索结果、分类或详情页选择章节后，任务会出现在这里。", "muted"),
            0,
            Qt.AlignHCenter,
        )
        self.content_layout.addWidget(self.empty_state)

        self.active_header = QWidget()
        ah = QHBoxLayout(self.active_header)
        ah.setContentsMargins(0, 0, 0, 0)
        self.active_title = label("任务队列", "h3")
        ah.addWidget(self.active_title)
        self.active_count = label("", "dim")
        ah.addWidget(self.active_count)
        ah.addStretch(1)
        self.content_layout.addWidget(self.active_header)
        self.active_layout = QVBoxLayout()
        self.active_layout.setContentsMargins(0, 0, 0, 0)
        self.active_layout.setSpacing(9)
        self.content_layout.addLayout(self.active_layout)

        self.history_header = QWidget()
        hh = QHBoxLayout(self.history_header)
        hh.setContentsMargins(0, 18, 0, 0)
        hh.addWidget(label("历史记录", "h3"))
        hh.addStretch(1)
        self.history_clear_btn = text_button("清空历史", "trash", cls="ghost")
        self.history_clear_btn.clicked.connect(self._clear_history)
        hh.addWidget(self.history_clear_btn)
        self.content_layout.addWidget(self.history_header)
        self.history_layout = QVBoxLayout()
        self.history_layout.setContentsMargins(0, 0, 0, 0)
        self.history_layout.setSpacing(7)
        self.content_layout.addLayout(self.history_layout)
        self.content_layout.addStretch(1)
        self.scroll.setWidget(content)
        outer.addWidget(self.scroll, 1)

    def _connect_manager(self) -> None:
        manager = self.ctx.downloads
        manager.job_added.connect(self._add_card)
        manager.job_updated.connect(self._update_card)
        manager.job_finished.connect(self._on_finished)
        manager.stats_changed.connect(self._refresh_stats)

    # ------------------------------------------------------------------
    def _add_card(self, job: DownloadJob) -> None:
        if job.id in self.cards:
            return
        if len(self.cards) >= self.MAX_VISIBLE:
            self._hidden_jobs += 1
            self._refresh_stats()
            self._update_empty()
            return
        card = TaskCard(self, job, self)
        self.cards[job.id] = card
        self.active_layout.insertWidget(0, card)
        self._refresh_stats()
        self._update_empty()

    def _update_card(self, job: DownloadJob) -> None:
        card = self.cards.get(job.id)
        if card is None:
            self._add_card(job)
        else:
            card.update_job(job)
        self._refresh_stats()

    def _on_finished(self, job: DownloadJob) -> None:
        card = self.cards.get(job.id)
        if card:
            card.update_job(job)
        self._refresh_stats()
        self._refresh_history()

    def _refresh_stats(self) -> None:
        stats = self.ctx.downloads.stats()
        self.stat_active.value_label.setText(str(stats["active"]))
        self.stat_done.value_label.setText(str(stats["completed"]))
        self.stat_failed.value_label.setText(str(stats["failed"]))
        history_bytes = sum(
            int(r.get("size") or 0)
            for r in self.ctx.downloads.history
            if r.get("id") not in self.ctx.downloads.jobs
        )
        self.stat_size.value_label.setText(format_size(stats["bytes"] + history_bytes))
        total = len(self.ctx.downloads.jobs)
        hidden = max(0, total - len(self.cards))
        self.active_count.setText(
            (f"{total} 个任务 · 显示最近 {len(self.cards)} 个" if hidden else f"{total} 个任务") if total else ""
        )
        self.cancel_all_btn.setEnabled(stats["active"] > 0)
        self.clear_btn.setEnabled(any(job.status in ("completed", "failed", "cancelled", "skipped") for job in self.ctx.downloads.jobs.values()))
        self._update_empty()

    def _refresh_history(self) -> None:
        while self.history_layout.count():
            item = self.history_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        current_ids = set(self.ctx.downloads.jobs)
        records = [r for r in self.ctx.downloads.history if r.get("id") not in current_ids]
        records.sort(key=lambda r: r.get("finished_at", 0), reverse=True)
        for record in records[:30]:
            self.history_layout.addWidget(HistoryRow(record))
        self.history_header.setVisible(bool(records))
        self._update_empty()

    def _update_empty(self) -> None:
        empty = not self.ctx.downloads.jobs and not self.ctx.downloads.history
        self.empty_state.setVisible(empty)
        self.active_header.setVisible(bool(self.ctx.downloads.jobs))

    def _cancel_all(self) -> None:
        if self.ctx.downloads.stats()["active"] <= 0:
            return
        if ConfirmDialog.ask(
            self.ctx.window,
            "取消全部任务",
            "确定要取消所有进行中的下载任务吗？已下载的临时图片会被清理。",
            "全部取消",
            danger=True,
        ):
            self.ctx.downloads.cancel_all()

    def _clear_finished(self) -> None:
        finished_ids = [
            job_id for job_id, job in self.ctx.downloads.jobs.items()
            if job.status in ("completed", "failed", "cancelled", "skipped")
        ]
        for job_id in finished_ids:
            card = self.cards.pop(job_id, None)
            if card:
                card.setParent(None)
                card.deleteLater()
        self.ctx.downloads.clear_finished()
        self._refresh_stats()
        self._refresh_history()
        self._update_empty()

    def _clear_history(self) -> None:
        if not self.ctx.downloads.history:
            return
        if ConfirmDialog.ask(
            self.ctx.window,
            "清空下载历史",
            "只会清除历史记录，不会删除已下载的文件。",
            "清空",
            danger=True,
        ):
            self.ctx.downloads.history.clear()
            self.ctx.downloads._save_history()
            self._refresh_history()
            self._refresh_stats()

    def _open_download_dir(self) -> None:
        path = self.ctx.settings.download_dir
        path.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def on_show(self) -> None:
        self._refresh_stats()
        self._refresh_history()
        self._update_empty()
