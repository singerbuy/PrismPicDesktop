"""Draft import / conversion panel with automatic and manual parameters."""
from __future__ import annotations

import json
import logging
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..context import AppContext
from ..gallery.rule_loader import bundled_rules_dir, user_rules_dir
from ..gallery.upstream import (
    DraftFileInfo,
    ManualRuleOptions,
    refresh_gallery_after_import,
)
from ..theme import apply_dark_titlebar
from .dialogs import ConfirmDialog

log = logging.getLogger(__name__)

STATUS_COLORS = {
    "可自动转换": "#7BE3A8",
    "可导入": "#7BE3A8",
    "已生成": "#8C93AA",
    "已导入": "#8C93AA",
    "同名已存在": "#FFB35C",
    "需手动调整": "#FFB35C",
    "已跳过": "#8C93AA",
}


class DraftImportDialog(QDialog):
    """Unified draft list, automatic processing and manual conversion panel."""

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.service = ctx.gallery.upstream
        self._files: list[DraftFileInfo] = []
        self._current_path: Path | None = None
        self.setWindowTitle("草稿导入与规则转换")
        self.setModal(True)
        self.resize(1240, 880)
        self.setMinimumSize(980, 720)
        self._build()
        self.refresh_files()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 16)
        root.setSpacing(10)
        title = QLabel("草稿导入与规则转换")
        title.setStyleSheet("color: #FFFFFF; font-size: 22px; font-weight: 700;")
        root.addWidget(title)
        self.summary = QLabel(
            "列表展示草稿文件与识别状态；自动处理支持 .py/.json 导入及源码转换，"
            "手动转换可修改参数并预览后写入。"
        )
        self.summary.setWordWrap(True)
        self.summary.setStyleSheet("color: #8C93AA; font-size: 12px;")
        root.addWidget(self.summary)

        splitter = QSplitter(Qt.Vertical)
        top = QSplitter(Qt.Horizontal)

        # -- draft list --------------------------------------------------
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(7)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["草稿文件", "类型", "状态", "说明"])
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.ExtendedSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.Stretch
        )
        self.table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeToContents
        )
        self.table.horizontalHeader().setSectionResizeMode(
            2, QHeaderView.ResizeToContents
        )
        self.table.horizontalHeader().setSectionResizeMode(
            3, QHeaderView.Stretch
        )
        self.table.itemSelectionChanged.connect(self._load_selected)
        self.table.itemDoubleClicked.connect(lambda _item: self._preview())
        left_layout.addWidget(self.table, 1)

        list_actions = QHBoxLayout()
        list_actions.setSpacing(7)
        self.refresh_btn = QPushButton("刷新列表")
        self.refresh_btn.setProperty("class", "ghost")
        self.refresh_btn.clicked.connect(self.refresh_files)
        self.auto_btn = QPushButton("自动处理所选")
        self.auto_btn.setProperty("class", "primary")
        self.auto_btn.setToolTip("对所选 .py/.json 直接导入，对源码自动分析并转换")
        self.auto_btn.clicked.connect(self._auto_process)
        self.manual_btn = QPushButton("手动转换所选")
        self.manual_btn.setProperty("class", "soft")
        self.manual_btn.setToolTip("载入选中文件的识别参数，可在右侧修改并预览")
        self.manual_btn.clicked.connect(self._manual_selected)
        list_actions.addWidget(self.refresh_btn)
        list_actions.addWidget(self.auto_btn)
        list_actions.addWidget(self.manual_btn)
        list_actions.addStretch(1)
        left_layout.addLayout(list_actions)
        top.addWidget(left)

        # -- form --------------------------------------------------------
        form_scroll = QScrollArea()
        form_scroll.setWidgetResizable(True)
        form_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        form_host = QWidget()
        form_layout = QVBoxLayout(form_host)
        form_layout.setContentsMargins(2, 0, 8, 0)
        form_layout.setSpacing(8)

        common = QGroupBox("基础参数")
        common_form = QFormLayout(common)
        common_form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.site_edit = QLineEdit()
        self.name_edit = QLineEdit()
        self.base_edit = QLineEdit()
        self.request_edit = QLineEdit()
        self.mode_combo = QComboBox()
        self.mode_combo.addItem("HTML 列表解析", "html")
        self.mode_combo.addItem("JSON 接口解析", "json")
        self.mode_combo.currentIndexChanged.connect(self._update_mode_fields)
        self.format_combo = QComboBox()
        self.format_combo.addItem(".py 适配器（推荐）", "py")
        self.format_combo.addItem(".json 声明式规则", "json")
        common_form.addRow("站点标识", self.site_edit)
        common_form.addRow("显示名称", self.name_edit)
        common_form.addRow("基础地址", self.base_edit)
        common_form.addRow("请求地址", self.request_edit)
        common_form.addRow("解析模式", self.mode_combo)
        common_form.addRow("输出格式", self.format_combo)
        form_layout.addWidget(common)

        paging = QGroupBox("请求与分页")
        paging_form = QFormLayout(paging)
        self.page_param_edit = QLineEdit()
        self.page_size_spin = QSpinBox()
        self.page_size_spin.setRange(1, 1000)
        self.page_value_combo = QComboBox()
        self.page_value_combo.addItem("页码（page）", "page")
        self.page_value_combo.addItem("偏移（(page - 1) × 每页）", "offset")
        self.tags_param_edit = QLineEdit()
        self.static_edit = QLineEdit()
        self.static_edit.setPlaceholderText('静态参数 JSON，例如 {"page":"post","s":"list"}')
        paging_form.addRow("页码参数名", self.page_param_edit)
        paging_form.addRow("每页条数", self.page_size_spin)
        paging_form.addRow("分页表达式", self.page_value_combo)
        paging_form.addRow("标签参数名", self.tags_param_edit)
        paging_form.addRow("静态参数", self.static_edit)
        form_layout.addWidget(paging)

        self.html_group = QGroupBox("HTML 列表参数")
        html_form = QFormLayout(self.html_group)
        self.item_selector_edit = QLineEdit()
        self.link_selector_edit = QLineEdit()
        self.image_selector_edit = QLineEdit()
        self.id_attr_edit = QLineEdit()
        self.id_prefix_spin = QSpinBox()
        self.id_prefix_spin.setRange(0, 16)
        self.title_sep_edit = QLineEdit()
        self.preview_attr_edit = QLineEdit()
        self.derive_combo = QComboBox()
        self.derive_combo.addItem("直接使用预览地址", "simple")
        self.derive_combo.addItem("缩略图路径 → 原图路径", "thumbnails")
        self.rating_combo = QComboBox()
        for label, value in (("安全", "s"), ("敏感", "q"), ("限制", "e")):
            self.rating_combo.addItem(label, value)
        html_form.addRow("列表选择器", self.item_selector_edit)
        html_form.addRow("链接选择器", self.link_selector_edit)
        html_form.addRow("图片选择器", self.image_selector_edit)
        html_form.addRow("ID 属性名", self.id_attr_edit)
        html_form.addRow("ID 前缀长度", self.id_prefix_spin)
        html_form.addRow("标签分隔正则", self.title_sep_edit)
        html_form.addRow("预览图属性", self.preview_attr_edit)
        html_form.addRow("原图路径规则", self.derive_combo)
        html_form.addRow("默认分级", self.rating_combo)
        form_layout.addWidget(self.html_group)

        self.json_group = QGroupBox("JSON 列表/字段参数")
        json_form = QFormLayout(self.json_group)
        self.list_path_edit = QLineEdit()
        self.list_path_edit.setPlaceholderText("例如 $.data[*]")
        json_form.addRow("列表路径", self.list_path_edit)
        self.field_edits: dict[str, QLineEdit] = {}
        for key, label in (
            ("id", "作品 ID 字段"),
            ("preview", "缩略图字段"),
            ("sample", "大图/样例字段"),
            ("file", "原图字段"),
            ("width", "宽度字段"),
            ("height", "高度字段"),
            ("tags", "标签字段"),
            ("rating", "分级字段"),
            ("score", "分数字段"),
            ("page_url", "详情页字段"),
        ):
            edit = QLineEdit()
            edit.setPlaceholderText("字段名或 JSONPath")
            self.field_edits[key] = edit
            json_form.addRow(label, edit)
        form_layout.addWidget(self.json_group)

        options_group = QGroupBox("写入选项")
        options_form = QFormLayout(options_group)
        self.target_combo = QComboBox()
        self.target_combo.addItem("用户规则目录", "user")
        self.target_combo.addItem("内置规则目录", "bundled")
        self.target_combo.addItem("自定义目录", "custom")
        self.target_combo.currentIndexChanged.connect(self._update_target_controls)
        target_row = QWidget()
        target_layout = QHBoxLayout(target_row)
        target_layout.setContentsMargins(0, 0, 0, 0)
        target_layout.setSpacing(5)
        self.target_path_edit = QLineEdit()
        self.target_path_edit.setPlaceholderText("自定义规则目录")
        self.target_browse_btn = QPushButton("浏览…")
        self.target_browse_btn.setProperty("class", "ghost")
        self.target_browse_btn.clicked.connect(self._browse_target)
        target_layout.addWidget(self.target_path_edit, 1)
        target_layout.addWidget(self.target_browse_btn)
        options_form.addRow("目标规则目录", self.target_combo)
        options_form.addRow("", target_row)
        self.basic_check = QCheckBox("基础功能模式（列表/搜索/原图）")
        self.basic_check.setChecked(True)
        self.strict_check = QCheckBox("强容错兜底（坏条目跳过，不中断整页）")
        self.strict_check.setChecked(True)
        self.overwrite_check = QCheckBox("覆盖同名规则")
        options_form.addRow("", self.basic_check)
        options_form.addRow("", self.strict_check)
        options_form.addRow("", self.overwrite_check)
        form_layout.addWidget(options_group)
        form_layout.addStretch(1)

        form_actions = QHBoxLayout()
        form_actions.setSpacing(7)
        self.preview_btn = QPushButton("预览")
        self.preview_btn.setProperty("class", "soft")
        self.preview_btn.clicked.connect(self._preview)
        self.write_btn = QPushButton("写入规则目录")
        self.write_btn.setProperty("class", "primary")
        self.write_btn.clicked.connect(self._write)
        form_actions.addWidget(self.preview_btn)
        form_actions.addWidget(self.write_btn)
        form_actions.addStretch(1)
        form_layout.addLayout(form_actions)

        form_scroll.setWidget(form_host)
        top.addWidget(form_scroll)
        top.setStretchFactor(0, 3)
        top.setStretchFactor(1, 2)
        splitter.addWidget(top)

        # -- preview / result -------------------------------------------
        self.tabs = QTabWidget()
        self.preview_edit = QPlainTextEdit()
        self.preview_edit.setReadOnly(True)
        self.preview_edit.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.preview_edit.setPlaceholderText("预览生成的 .py / .json 内容")
        self.result_edit = QPlainTextEdit()
        self.result_edit.setReadOnly(True)
        self.result_edit.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.result_edit.setPlaceholderText("导入/转换结果")
        self.tabs.addTab(self.preview_edit, "预览")
        self.tabs.addTab(self.result_edit, "结果")
        splitter.addWidget(self.tabs)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        root.addWidget(splitter, 1)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.setStyleSheet("color: #8C93AA; font-size: 12px;")
        root.addWidget(self.status)

        close_row = QHBoxLayout()
        close_row.addStretch(1)
        close = QPushButton("关闭")
        close.setProperty("class", "ghost")
        close.clicked.connect(self.reject)
        close_row.addWidget(close)
        root.addLayout(close_row)

        self._update_mode_fields()
        self._update_target_controls()

    # ------------------------------------------------------------------
    def showEvent(self, event) -> None:
        super().showEvent(event)
        apply_dark_titlebar(self)

    def _target_dir(self) -> Path:
        mode = str(self.target_combo.currentData() or "user")
        if mode == "bundled":
            return bundled_rules_dir()
        if mode == "custom":
            raw = self.target_path_edit.text().strip()
            if raw:
                return Path(raw).expanduser()
        return user_rules_dir()

    def _remember_target(self, target: Path) -> None:
        # The registry loader scans this setting; keep it in sync so a custom
        # target is actually reloaded after writing.
        mode = str(self.target_combo.currentData() or "user")
        try:
            self.ctx.settings.set(
                "gallery_rules_import_dir",
                str(target) if mode == "custom" else "",
            )
        except Exception:
            pass

    def _update_target_controls(self, *_args) -> None:
        custom = str(self.target_combo.currentData() or "user") == "custom"
        self.target_path_edit.setEnabled(custom)
        self.target_browse_btn.setEnabled(custom)

    def _browse_target(self) -> None:
        selected = QFileDialog.getExistingDirectory(
            self, "选择规则目录", str(self._target_dir())
        )
        if selected:
            self.target_path_edit.setText(selected)

    def _update_mode_fields(self, *_args) -> None:
        json_mode = str(self.mode_combo.currentData() or "html") == "json"
        self.html_group.setEnabled(not json_mode)
        self.json_group.setEnabled(json_mode)

    def refresh_files(self) -> None:
        try:
            infos = self.service.scan_draft_files(self._target_dir())
        except Exception as exc:
            self.status.setText(f"读取草稿目录失败：{exc}")
            return
        self._files = list(infos)
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        for row, info in enumerate(infos):
            self.table.insertRow(row)
            values = [
                info.relative,
                info.suffix or "-",
                info.status,
                info.reason,
            ]
            for column, text in enumerate(values):
                item = QTableWidgetItem(str(text))
                if column == 2:
                    color = STATUS_COLORS.get(info.status)
                    if color:
                        item.setForeground(QColor(color))
                self.table.setItem(row, column, item)
        self.table.blockSignals(False)
        self.summary.setText(
            f"草稿文件 {len(infos)} 个 · 可自动转换 "
            f"{sum(1 for i in infos if i.status == '可自动转换')} · 可导入 "
            f"{sum(1 for i in infos if i.status == '可导入')} · 需手动调整 "
            f"{sum(1 for i in infos if i.status == '需手动调整')} · 已处理 "
            f"{sum(1 for i in infos if i.status in ('已生成', '已导入'))}"
        )
        if infos:
            self.table.selectRow(0)
        else:
            self._current_path = None
            self.preview_edit.clear()

    def _selected_infos(self) -> list[DraftFileInfo]:
        rows = sorted({index.row() for index in self.table.selectionModel().selectedRows()})
        return [self._files[row] for row in rows if 0 <= row < len(self._files)]

    def _load_selected(self) -> None:
        infos = self._selected_infos()
        if not infos:
            return
        info = infos[0]
        if info.suffix in (".py", ".json"):
            self._current_path = info.path
            self.site_edit.setText(info.site_id or info.path.stem)
            self.name_edit.setText(info.path.stem)
            self.base_edit.clear()
            self.request_edit.clear()
            self.status.setText(
                f"{info.relative}：已是规则文件，可直接使用“自动处理所选”导入。"
            )
            return
        if info.suffix not in (
            ".ts",
            ".tsx",
            ".js",
            ".jsx",
            ".mjs",
            ".cjs",
        ):
            self._current_path = None
            self.status.setText(
                f"{info.relative}：不是可转换源码，自动处理时会按类型跳过。"
            )
            return
        self._current_path = info.path
        try:
            options = self.service.manual_defaults(info.path)
        except Exception as exc:
            self.status.setText(f"无法读取识别参数：{exc}")
            return
        self._fill_options(options)
        self.status.setText(
            f"已载入 {info.relative} 的自动识别参数，可修改后预览/写入。"
        )

    def _fill_options(self, options: ManualRuleOptions) -> None:
        self.site_edit.setText(options.site_id)
        self.name_edit.setText(options.name)
        self.base_edit.setText(options.base_url)
        self.request_edit.setText(options.request_url)
        self.mode_combo.setCurrentIndex(
            max(0, self.mode_combo.findData(options.mode))
        )
        self.page_param_edit.setText(options.page_param)
        self.page_size_spin.setValue(max(1, int(options.page_size)))
        self.page_value_combo.setCurrentIndex(
            max(0, self.page_value_combo.findData(options.page_value))
        )
        self.tags_param_edit.setText(options.tags_param)
        self.static_edit.setText(
            json.dumps(options.static_params or {}, ensure_ascii=False)
        )
        self.item_selector_edit.setText(options.item_selector)
        self.link_selector_edit.setText(options.link_selector)
        self.image_selector_edit.setText(options.image_selector)
        self.id_attr_edit.setText(options.id_attr)
        self.id_prefix_spin.setValue(max(0, int(options.id_prefix_len)))
        self.title_sep_edit.setText(options.title_sep)
        self.preview_attr_edit.setText(options.preview_attr)
        self.derive_combo.setCurrentIndex(
            max(0, self.derive_combo.findData(options.derive_mode))
        )
        self.rating_combo.setCurrentIndex(
            max(0, self.rating_combo.findData(options.rating))
        )
        self.list_path_edit.setText(options.list_path)
        for key, edit in self.field_edits.items():
            edit.setText(str(options.field_map.get(key, "")))
        self.basic_check.setChecked(bool(options.basic_only))
        self.strict_check.setChecked(bool(options.strict_fallback))
        self._update_mode_fields()
        self._update_target_controls()

    def _collect_options(self) -> ManualRuleOptions:
        raw = self.static_edit.text().strip()
        static_params: dict[str, str] = {}
        if raw:
            try:
                parsed = json.loads(raw)
            except Exception as exc:
                raise ValueError(f"静态参数 JSON 无效：{exc}") from exc
            if not isinstance(parsed, dict):
                raise ValueError("静态参数必须是 JSON 对象")
            static_params = {str(k): str(v) for k, v in parsed.items()}
        fields = {
            key: edit.text().strip()
            for key, edit in self.field_edits.items()
            if edit.text().strip()
        }
        return ManualRuleOptions(
            site_id=self.site_edit.text().strip(),
            name=self.name_edit.text().strip(),
            base_url=self.base_edit.text().strip(),
            request_url=self.request_edit.text().strip(),
            mode=str(self.mode_combo.currentData() or "html"),
            output_format=str(self.format_combo.currentData() or "py"),
            page_param=self.page_param_edit.text().strip(),
            page_size=self.page_size_spin.value(),
            page_value=str(self.page_value_combo.currentData() or "page"),
            tags_param=self.tags_param_edit.text().strip(),
            static_params=static_params,
            item_selector=self.item_selector_edit.text().strip(),
            link_selector=self.link_selector_edit.text().strip(),
            image_selector=self.image_selector_edit.text().strip(),
            id_attr=self.id_attr_edit.text().strip(),
            id_prefix_len=self.id_prefix_spin.value(),
            title_sep=self.title_sep_edit.text(),
            preview_attr=self.preview_attr_edit.text().strip(),
            rating=str(self.rating_combo.currentData() or "s"),
            derive_mode=str(self.derive_combo.currentData() or "simple"),
            list_path=self.list_path_edit.text().strip(),
            field_map=fields,
            basic_only=self.basic_check.isChecked(),
            strict_fallback=self.strict_check.isChecked(),
        )

    def _preview(self) -> None:
        if self._current_path is None:
            self.status.setText("请先选择一个草稿源码文件。")
            return
        try:
            options = self._collect_options()
        except Exception as exc:
            self.status.setText(str(exc))
            return
        preview = self.service.preview_manual_rule(self._current_path, options)
        self.tabs.setCurrentIndex(0)
        if preview.error:
            self.preview_edit.setPlainText(f"// 预览失败\n{preview.error}")
            self.status.setText(preview.error)
            return
        self.preview_edit.setPlainText(preview.content)
        self.status.setText(
            f"预览：{preview.filename} · {preview.mode} · "
            f"{len(preview.content)} 字符"
        )

    def _write(self) -> None:
        if self._current_path is None:
            self.status.setText("请先选择一个草稿源码文件。")
            return
        try:
            options = self._collect_options()
        except Exception as exc:
            self.status.setText(str(exc))
            return
        preview = self.service.preview_manual_rule(self._current_path, options)
        if preview.error:
            self.tabs.setCurrentIndex(0)
            self.preview_edit.setPlainText(preview.error)
            self.status.setText(preview.error)
            return
        target = self._target_dir()
        if not ConfirmDialog.ask(
            self,
            "写入手动转换规则",
            f"将生成 {preview.filename} 到：\n{target}\n"
            f"输出格式：{preview.output_format}；"
            f"基础模式：{'是' if options.basic_only else '否'}；"
            f"强容错：{'是' if options.strict_fallback else '否'}。继续吗？",
            "写入",
        ):
            return
        self._remember_target(target)
        report = self.service.write_manual_rule(
            self._current_path,
            options,
            target=target,
            overwrite=self.overwrite_check.isChecked(),
        )
        self._show_report(report)
        refresh_gallery_after_import(self.ctx, report)
        self.refresh_files()

    def _auto_process(self) -> None:
        infos = self._selected_infos()
        if not infos:
            self.status.setText("请先选择要处理的草稿文件。")
            return
        if not ConfirmDialog.ask(
            self,
            "自动处理草稿",
            f"将自动处理选中的 {len(infos)} 个文件：规则文件直接导入，"
            "源码文件自动分析并转换。同名默认跳过。继续吗？",
            "开始处理",
        ):
            return
        target = self._target_dir()
        self._remember_target(target)
        report = self.service.convert_draft_files(
            [info.path for info in infos],
            target=target,
            overwrite=self.overwrite_check.isChecked(),
        )
        self._show_report(report)
        refresh_gallery_after_import(self.ctx, report)
        self.refresh_files()

    def _manual_selected(self) -> None:
        infos = self._selected_infos()
        if not infos:
            self.status.setText("请先选择一个草稿源码文件。")
            return
        self.table.selectRow(self._files.index(infos[0]))
        self._load_selected()
        self._preview()

    def _show_report(self, report) -> None:
        details = report.details()
        log.info("draft import panel result:\n%s", details)
        self.result_edit.setPlainText(details)
        self.tabs.setCurrentIndex(1)
        self.status.setText(report.summary())
        try:
            toast = getattr(getattr(self.ctx, "window", None), "toast", None)
            if callable(toast):
                kind = (
                    "success"
                    if (report.generated or report.copied)
                    else ("warning" if report.failed else "info")
                )
                toast(report.summary(), kind, 6500)
        except Exception:
            pass

    def closeEvent(self, event) -> None:
        super().closeEvent(event)


def open_draft_import_dialog(ctx: AppContext, parent: QWidget | None = None) -> None:
    dialog = DraftImportDialog(ctx, parent)
    dialog.exec()
