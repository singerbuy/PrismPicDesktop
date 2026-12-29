"""Dialog for GitHub upstream diff preview and draft sync."""
from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from ..context import AppContext
from ..gallery.upstream import refresh_gallery_after_import
from ..theme import apply_dark_titlebar
from ..workers import run_async
from .dialogs import ConfirmDialog

log = logging.getLogger(__name__)

STATUS_LABELS = {"added": "新增", "modified": "修改", "deleted": "删除"}
STATUS_COLORS = {"added": "#7BE3A8", "modified": "#FFB35C", "deleted": "#FF7C89"}


class UpstreamUpdateDialog(QDialog):
    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.service = ctx.gallery.upstream
        self._report = None
        self.setWindowTitle("检查上游更新")
        self.setModal(True)
        self.resize(1120, 760)
        self.setMinimumSize(860, 560)
        self._build()
        QTimer.singleShot(150, self._check)

    # -- UI --------------------------------------------------------------
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 20, 22, 18)
        root.setSpacing(10)
        title = QLabel("GitHub 上游更新")
        title.setStyleSheet("color: #FFFFFF; font-size: 22px; font-weight: 700;")
        root.addWidget(title)
        self.summary = QLabel("")
        self.summary.setStyleSheet("color: #8C93AA; font-size: 12px;")
        self.summary.setWordWrap(True)
        root.addWidget(self.summary)
        self.status = QLabel("准备检查…")
        self.status.setStyleSheet("color: #8C93AA; font-size: 12px;")
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        splitter = QSplitter(Qt.Horizontal)
        self.files = QListWidget()
        self.files.setMinimumWidth(300)
        self.files.setMaximumWidth(430)
        self.files.setStyleSheet(
            "QListWidget { background: #121521; border: 1px solid rgba(255,255,255,0.10);"
            " border-radius: 10px; padding: 5px; }"
            "QListWidget::item { padding: 7px 8px; border-radius: 6px; }"
            "QListWidget::item:selected { background: rgba(255,79,123,0.24); color: #FFFFFF; }"
        )
        self.files.currentRowChanged.connect(self._show_current)
        splitter.addWidget(self.files)

        diff_box = QFrame()
        diff_box.setStyleSheet(
            "QFrame { background: #0B0D14; border: 1px solid rgba(255,255,255,0.10);"
            " border-radius: 10px; }"
        )
        diff_layout = QVBoxLayout(diff_box)
        diff_layout.setContentsMargins(0, 0, 0, 0)
        self.diff = QPlainTextEdit()
        self.diff.setReadOnly(True)
        self.diff.setLineWrapMode(QPlainTextEdit.NoWrap)
        font = QFont("Consolas", 9)
        font.setStyleHint(QFont.Monospace)
        self.diff.setFont(font)
        self.diff.setStyleSheet(
            "QPlainTextEdit { background: transparent; border: none; padding: 8px;"
            " color: #C9CDDB; selection-background-color: #FF4F7B; }"
        )
        diff_layout.addWidget(self.diff)
        splitter.addWidget(diff_box)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        root.addWidget(splitter, 1)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.check_btn = QPushButton("重新检查")
        self.check_btn.setProperty("class", "soft")
        self.check_btn.clicked.connect(self._check)
        self.export_btn = QPushButton("导出差异…")
        self.export_btn.setProperty("class", "ghost")
        self.export_btn.setEnabled(False)
        self.export_btn.clicked.connect(self._export)
        self.sync_btn = QPushButton("同步到草稿")
        self.sync_btn.setProperty("class", "primary")
        self.sync_btn.setEnabled(False)
        self.sync_btn.clicked.connect(self._sync)
        self.import_btn = QPushButton("导入草稿规则")
        self.import_btn.setProperty("class", "soft")
        self.import_btn.setToolTip(
            "把草稿中的 *.json / *.py 复制到规则目录，跳过同名文件"
        )
        self.import_btn.clicked.connect(self._import_draft)
        self.convert_btn = QPushButton("转换草稿为 .py…")
        self.convert_btn.setProperty("class", "soft")
        self.convert_btn.setToolTip(
            "选择单个或少量草稿文件，转换为基础功能模式的 .py 适配器"
        )
        self.convert_btn.clicked.connect(self._convert_draft)
        self.draft_panel_btn = QPushButton("草稿导入/手动转换…")
        self.draft_panel_btn.setProperty("class", "primary")
        self.draft_panel_btn.setToolTip(
            "展示草稿文件状态，支持自动处理与手动参数转换/预览"
        )
        self.draft_panel_btn.clicked.connect(self._open_draft_panel)
        self.overwrite_check = QCheckBox("覆盖同名")
        self.overwrite_check.setToolTip("开启后会用草稿内容覆盖已导入/已生成规则")
        self.open_btn = QPushButton("打开草稿目录")
        self.open_btn.setProperty("class", "ghost")
        self.open_btn.clicked.connect(self._open_draft)
        close_btn = QPushButton("关闭")
        close_btn.setProperty("class", "ghost")
        close_btn.clicked.connect(self.reject)
        actions.addWidget(self.check_btn)
        actions.addWidget(self.export_btn)
        actions.addWidget(self.sync_btn)
        actions.addWidget(self.import_btn)
        actions.addWidget(self.convert_btn)
        actions.addWidget(self.draft_panel_btn)
        actions.addWidget(self.overwrite_check)
        actions.addWidget(self.open_btn)
        actions.addStretch(1)
        actions.addWidget(close_btn)
        root.addLayout(actions)

        try:
            config = self.service.config()
            self.summary.setText(
                f"仓库 {config['repo']}  ·  分支 {config['branch']}"
                f"  ·  路径 {', '.join(config['prefixes']) or '全部'}"
            )
        except Exception as exc:
            self.summary.setText(f"配置错误：{exc}")

    def showEvent(self, event) -> None:
        super().showEvent(event)
        apply_dark_titlebar(self)

    # -- check -----------------------------------------------------------
    def _check(self) -> None:
        self.status.setText("正在通过 GitHub API 检查更新…")
        self.status.setStyleSheet("color: #8C93AA; font-size: 12px;")
        self.check_btn.setEnabled(False)
        self.export_btn.setEnabled(False)
        self.sync_btn.setEnabled(False)
        self.files.clear()
        self.diff.setPlainText("")
        run_async(
            self.service.check,
            on_result=self._on_report,
            on_error=self._on_error,
            pool=self.ctx.gallery.pool,
        )

    def _on_report(self, report) -> None:
        self._report = report
        self.check_btn.setEnabled(True)
        self.sync_btn.setEnabled(bool(report.changes))
        self.export_btn.setEnabled(bool(report.changes))
        for index, change in enumerate(report.changes):
            label = STATUS_LABELS.get(change.status, change.status)
            item = QListWidgetItem(f"[{label}] {change.path}")
            item.setData(Qt.UserRole, index)
            item.setForeground(QColor(STATUS_COLORS.get(change.status, "#C9CDDB")))
            self.files.addItem(item)
        if report.changes:
            self.files.setCurrentRow(0)
            self.status.setText(
                f"发现 {len(report.changes)} 个变更（{report.label}）"
                + (f"；{len(report.errors)} 个文件跳过" if report.errors else "")
            )
            self.status.setStyleSheet("color: #FFB35C; font-size: 12px;")
        else:
            self.status.setText(
                f"已是最新：{report.label}（{len(report.manifest)} 个文件）"
            )
            self.status.setStyleSheet("color: #7BE3A8; font-size: 12px;")
            self.diff.setPlainText("上游没有变更。")
        if report.truncated:
            self.status.setText(self.status.text() + "；GitHub 树被截断，结果可能不完整")

    def _on_error(self, message: str) -> None:
        self.check_btn.setEnabled(True)
        self.status.setText(f"检查失败：{message}")
        self.status.setStyleSheet("color: #FF7C89; font-size: 12px;")

    def _show_current(self, row: int) -> None:
        if self._report is None or row < 0 or row >= len(self._report.changes):
            self.diff.setPlainText("")
            return
        self.diff.setPlainText(self._report.changes[row].diff)

    # -- actions ---------------------------------------------------------
    def _export(self) -> None:
        if self._report is None:
            return
        default = (
            f"upstream-{self._report.owner}-{self._report.repo}"
            f"-{self._report.branch}.diff"
        )
        selected, _filter = QFileDialog.getSaveFileName(
            self, "导出上游差异", default, "Diff 文件 (*.diff);;文本文件 (*.txt);;所有文件 (*)"
        )
        if not selected:
            return
        try:
            self.service.export_diff(self._report, Path(selected))
        except Exception as exc:
            self.status.setText(f"导出失败：{exc}")
            return
        self.status.setText(f"差异已导出：{selected}")

    def _sync(self) -> None:
        if self._report is None or not self._report.changes:
            return
        if not ConfirmDialog.ask(
            self,
            "同步到草稿",
            f"将 {len(self._report.changes)} 个上游文件变更写入草稿目录，"
            "不会修改已启用规则，也不会改变站点启用/禁用状态。继续吗？",
            "同步",
        ):
            return
        try:
            written, draft = self.service.sync(self._report)
        except Exception as exc:
            self.status.setText(f"同步失败：{exc}")
            return
        self.sync_btn.setEnabled(False)
        self.status.setText(f"已写入 {written} 个文件到草稿：{draft}")
        self.status.setStyleSheet("color: #7BE3A8; font-size: 12px;")

    def _import_draft(self) -> None:
        if not ConfirmDialog.ask(
            self,
            "导入草稿规则",
            "将把草稿目录中的 *.json / *.py 复制到规则目录；"
            "同名文件默认跳过，不会覆盖现有规则。继续吗？",
            "导入",
        ):
            return
        try:
            report = self.service.import_and_reload(
                overwrite=bool(self.overwrite_check.isChecked())
            )
        except Exception as exc:
            log.warning("draft import failed", exc_info=True)
            self.status.setText(f"导入失败：{exc}")
            self.status.setStyleSheet("color: #FF7C89; font-size: 12px;")
            return
        refresh_gallery_after_import(self.ctx, report)
        details = report.details()
        log.info("draft import result:\n%s", details)
        # Show the full per-file statistics in the diff pane, not just a toast.
        self.diff.setPlainText(details)
        if report.copied:
            style = "color: #7BE3A8; font-size: 12px;"
        elif report.failed:
            style = "color: #FF7C89; font-size: 12px;"
        else:
            style = "color: #FFB35C; font-size: 12px;"
        self.status.setText(report.summary())
        self.status.setStyleSheet(style)
        self.import_btn.setEnabled(True)
        try:
            window = getattr(self.ctx, "window", None)
            toast = getattr(window, "toast", None)
            if callable(toast):
                kind = "success" if report.copied else (
                    "warning" if report.failed else "info"
                )
                toast(report.summary(), kind, 6000)
        except Exception:
            pass

    def _convert_draft(self) -> None:
        draft = self.service.draft_dir()
        try:
            draft.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        paths, _selected_filter = QFileDialog.getOpenFileNames(
            self,
            "选择草稿文件转换为 .py",
            str(draft),
            "规则或源码 (*.py *.json *.ts *.tsx *.js *.jsx *.mjs *.cjs);;"
            "所有文件 (*)",
        )
        if not paths:
            return
        if not ConfirmDialog.ask(
            self,
            "转换草稿为 .py",
            f"将把选中的 {len(paths)} 个草稿文件转换/复制到规则目录；"
            "生成规则默认使用基础功能模式（列表/搜索/原图），"
            "同名文件默认跳过。继续吗？",
            "转换",
        ):
            return
        try:
            report = self.service.convert_draft_files(
                [Path(item) for item in paths],
                overwrite=bool(self.overwrite_check.isChecked()),
            )
        except Exception as exc:
            log.warning("draft conversion failed", exc_info=True)
            self.status.setText(f"转换失败：{exc}")
            self.status.setStyleSheet("color: #FF7C89; font-size: 12px;")
            return
        refresh_gallery_after_import(self.ctx, report)
        details = report.details()
        log.info("draft conversion result:\n%s", details)
        self.diff.setPlainText(details)
        if report.generated or report.copied:
            style = "color: #7BE3A8; font-size: 12px;"
        elif report.failed:
            style = "color: #FF7C89; font-size: 12px;"
        else:
            style = "color: #FFB35C; font-size: 12px;"
        self.status.setText(report.summary())
        self.status.setStyleSheet(style)
        try:
            window = getattr(self.ctx, "window", None)
            toast = getattr(window, "toast", None)
            if callable(toast):
                kind = "success" if (report.generated or report.copied) else (
                    "warning" if report.failed else "info"
                )
                toast(report.summary(), kind, 7000)
        except Exception:
            pass

    def _open_draft_panel(self) -> None:
        try:
            from .draft_import_dialog import open_draft_import_dialog

            open_draft_import_dialog(self.ctx, self)
        except Exception as exc:
            log.warning("draft import panel failed", exc_info=True)
            self.status.setText(f"打开草稿导入面板失败：{exc}")
            self.status.setStyleSheet("color: #FF7C89; font-size: 12px;")

    def _open_draft(self) -> None:
        try:
            draft = self.service.draft_dir()
            draft.mkdir(parents=True, exist_ok=True)
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(draft)))
        except Exception as exc:
            self.status.setText(f"无法打开草稿目录：{exc}")
