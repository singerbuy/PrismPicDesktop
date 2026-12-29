"""Settings page: download, reading, account and cache."""
from __future__ import annotations

import logging
import time
from pathlib import Path

from PySide6.QtCore import QEvent, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ..config import (
    APP_VERSION,
    DATA_DIR,
    FORMATS,
    UPDATE_RELEASES_URL,
    default_download_dir,
    default_gallery_download_dir,
)
from ..context import AppContext
from ..theme import ACCENT, GOLD, GREEN, PURPLE, icon, rgba
from ..upscale import MODEL_ORDER, MODEL_SPECS, model_label
from ..widgets.base import Avatar, SegmentedControl, divider, label, text_button
from ..widgets.dialogs import ConfirmDialog
from ..widgets.feedback import PageHeader

log = logging.getLogger(__name__)


class FormatOption(QFrame):
    clicked = None

    def __init__(self, fmt: str, info: dict, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.fmt = fmt
        self.setObjectName("FormatCard")
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(264, 104)
        self.setProperty("selected", False)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 14, 14, 14)
        layout.setSpacing(12)
        color = {"zip": GOLD, "pdf": "#D9534F", "images": GREEN}.get(fmt, ACCENT)
        icon_box = QLabel()
        icon_box.setFixedSize(44, 44)
        icon_box.setPixmap(icon(info["icon"], color, 21).pixmap(21, 21))
        icon_box.setAlignment(Qt.AlignCenter)
        icon_box.setStyleSheet(
            f"background: {rgba(color, 0.1)}; border: 1px solid {rgba(color, 0.18)}; border-radius: 12px;"
        )
        icon_box.setAttribute(Qt.WA_TransparentForMouseEvents)
        layout.addWidget(icon_box)
        text = QVBoxLayout()
        text.setSpacing(2)
        title = label(info["title"], "h3")
        title.setStyleSheet("font-size: 14px;")
        desc = label(info["desc"], "dim", wrap=True)
        desc.setMaximumWidth(150)
        for child in (title, desc):
            child.setAttribute(Qt.WA_TransparentForMouseEvents)
        text.addWidget(title)
        text.addWidget(desc)
        layout.addLayout(text, 1)
        self.check = QLabel()
        self.check.setFixedSize(22, 22)
        self.check.setPixmap(icon("check", "#FFFFFF", 13).pixmap(13, 13))
        self.check.setAlignment(Qt.AlignCenter)
        self.check.setStyleSheet(
            f"background: {ACCENT}; border-radius: 11px;"
        )
        self.check.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.check.hide()
        layout.addWidget(self.check, 0, Qt.AlignTop)
        for child in (icon_box, title, desc, self.check):
            child.installEventFilter(self)

    def _activate(self) -> None:
        parent = self.parentWidget()
        while parent and not hasattr(parent, "set_format"):
            parent = parent.parentWidget()
        if parent:
            parent.set_format(self.fmt)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._activate()
        super().mouseReleaseEvent(event)

    def eventFilter(self, obj, event) -> bool:
        if event.type() == QEvent.MouseButtonRelease and event.button() == Qt.LeftButton:
            self._activate()
            return True
        return super().eventFilter(obj, event)

    def set_selected(self, selected: bool) -> None:
        self.setProperty("selected", selected)
        self.check.setVisible(selected)
        self.style().unpolish(self)
        self.style().polish(self)


class SettingsPage(QWidget):
    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._loading = True
        self._format_cards: dict[str, FormatOption] = {}
        self.proxy_value: QLabel | None = None
        self._build()
        self._load_values()
        self._loading = False
        from ..gallery.tags_cn import connect_tag_refresh

        connect_tag_refresh(self, self._update_tags_status)

    # ------------------------------------------------------------------
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        content = QWidget()
        self.layout_ = QVBoxLayout(content)
        self.layout_.setContentsMargins(30, 24, 30, 40)
        self.layout_.setSpacing(16)

        header = PageHeader("设置", "自定义下载方式、目录与阅读选项，修改后自动保存")
        self.save_state = label("", "dim")
        header.add_widget(self.save_state)
        self.save_btn = text_button("保存设置", "check", cls="primary")
        self.save_btn.clicked.connect(self.save)
        header.add_widget(self.save_btn)
        self.layout_.addWidget(header)

        self.layout_.addWidget(self._build_download_card())
        self.layout_.addWidget(self._build_domain_card())
        self.layout_.addWidget(self._build_format_card())
        self.layout_.addWidget(self._build_options_card())
        self.layout_.addWidget(self._build_reading_card())
        self.layout_.addWidget(self._build_gallery_card())
        self.layout_.addWidget(self._build_account_card())
        self.layout_.addWidget(self._build_about_card())
        self.layout_.addStretch(1)
        scroll.setWidget(content)
        outer.addWidget(scroll)

    def _section_card(self, icon_name: str, title: str, subtitle: str) -> tuple[QFrame, QVBoxLayout]:
        card = QFrame()
        card.setProperty("card", "true")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(14)
        head = QHBoxLayout()
        head.setSpacing(12)
        ic = QLabel()
        ic.setFixedSize(38, 38)
        ic.setPixmap(icon(icon_name, "#F0A060", 18).pixmap(18, 18))
        ic.setAlignment(Qt.AlignCenter)
        ic.setStyleSheet(
            "background: rgba(232, 132, 60, 20); border: 1px solid rgba(232, 132, 60, 36); border-radius: 11px;"
        )
        head.addWidget(ic)
        col = QVBoxLayout()
        col.setSpacing(2)
        col.addWidget(label(title, "h3"))
        col.addWidget(label(subtitle, "dim"))
        head.addLayout(col)
        head.addStretch(1)
        layout.addLayout(head)
        return card, layout

    def _build_download_card(self) -> QWidget:
        card, layout = self._section_card(
            "folder", "下载位置", "每部漫画一个文件夹，章节再单独建子文件夹"
        )
        row = QHBoxLayout()
        row.setSpacing(8)
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText("选择下载保存目录")
        self.path_edit.setMinimumHeight(42)
        self.path_edit.editingFinished.connect(self.save)
        browse = text_button("浏览…", "folder", cls="soft")
        browse.clicked.connect(self._choose_dir)
        open_btn = text_button("打开", "external", cls="ghost")
        open_btn.clicked.connect(self._open_dir)
        row.addWidget(self.path_edit, 1)
        row.addWidget(browse)
        row.addWidget(open_btn)
        layout.addLayout(row)
        self.path_hint = label("", "dim")
        layout.addWidget(self.path_hint)
        return card

    def _build_domain_card(self) -> QWidget:
        card, layout = self._section_card(
            "wifi",
            "JM 域名",
            "检测可用的 API / 网页 / 图床域名并自动保存，后续请求优先使用",
        )
        grid = QGridLayout()
        grid.setHorizontalSpacing(20)
        grid.setVerticalSpacing(8)
        self.domain_api_label = label("未检测", "muted")
        self.domain_html_label = label("未检测", "muted")
        self.domain_image_label = label("未检测", "muted")
        self.domain_status_label = label("尚未检测", "dim")
        for name, value_label in (
            ("API 域名", self.domain_api_label),
            ("网页域名", self.domain_html_label),
            ("图床域名", self.domain_image_label),
            ("检测时间", self.domain_status_label),
        ):
            value_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            value_label.setWordWrap(True)
        rows = (
            ("API 域名", self.domain_api_label),
            ("网页域名", self.domain_html_label),
            ("图床域名", self.domain_image_label),
            ("最近检测", self.domain_status_label),
        )
        for index, (name, widget) in enumerate(rows):
            grid.addWidget(label(name, "dim"), index, 0, Qt.AlignTop)
            grid.addWidget(widget, index, 1)
        grid.setColumnStretch(1, 1)
        layout.addLayout(grid)

        actions = QHBoxLayout()
        actions.setSpacing(10)
        self.domain_btn = text_button("立即检测并保存", "refresh", cls="primary")
        self.domain_btn.clicked.connect(
            lambda: self.ctx.window.run_domain_detection(manual=True)
        )
        actions.addWidget(self.domain_btn)
        self.domain_auto = QCheckBox("启动时自动检测（域名变化时自动保存）")
        self.domain_auto.setToolTip(
            "启用后会在启动时检测一次 JM 域名；检测结果保存到设置并在后续启动中优先使用"
        )
        self.domain_auto.toggled.connect(self._on_change)
        actions.addWidget(self.domain_auto)
        actions.addStretch(1)
        layout.addLayout(actions)
        layout.addWidget(
            label(
                "检测会并行测试候选 API / 网页域名，自动跳过超时、证书异常和 Cloudflare 验证页面；"
                "检测结果仅用于 JM 漫画请求，自动优先使用可用线路。",
                "dim",
                wrap=True,
            )
        )
        return card

    def refresh_domains_status(self) -> None:
        try:
            summary = self.ctx.service.domain_summary()
        except Exception:
            return
        api = summary.get("saved_api") or summary.get("api") or []
        html = summary.get("saved_html") or summary.get("html") or []
        self.domain_api_label.setText("、".join(list(api)[:3]) or "未检测")
        self.domain_html_label.setText("、".join(list(html)[:3]) or "未检测")
        self.domain_image_label.setText(str(summary.get("image") or "未检测"))
        checked = float(summary.get("checked_at") or 0)
        if checked > 0:
            self.domain_status_label.setText(
                time.strftime("%Y-%m-%d %H:%M", time.localtime(checked))
            )
        else:
            self.domain_status_label.setText("尚未检测")

    def _build_format_card(self) -> QWidget:
        card, layout = self._section_card(
            "image", "下载格式", "选择章节的保存方式，对后续新任务生效"
        )
        row = QHBoxLayout()

        row.setSpacing(12)
        for fmt, info in FORMATS.items():
            option = FormatOption(fmt, info)
            self._format_cards[fmt] = option
            row.addWidget(option)
        row.addStretch(1)
        layout.addLayout(row)
        note = label("ZIP / PDF 会在章节文件夹内生成单个文件；图片模式保留原始格式。", "dim")
        layout.addWidget(note)
        return card

    def _build_options_card(self) -> QWidget:
        card, layout = self._section_card(
            "settings", "下载设置", "根据网络状况调整并发，失败的任务可在下载页重试"
        )
        grid = QGridLayout()
        grid.setHorizontalSpacing(20)
        grid.setVerticalSpacing(12)
        grid.addWidget(label("图片并发数", "muted"), 0, 0)
        self.image_threads = QSpinBox()
        self.image_threads.setRange(1, 8)
        self.image_threads.setSuffix(" 线程")
        self.image_threads.setFixedWidth(120)
        self.image_threads.valueChanged.connect(self._on_change)
        grid.addWidget(self.image_threads, 0, 1)
        grid.addWidget(label("章节并发数", "muted"), 0, 2)
        self.chapter_threads = QSpinBox()
        self.chapter_threads.setRange(1, 4)
        self.chapter_threads.setSuffix(" 任务")
        self.chapter_threads.setFixedWidth(120)
        self.chapter_threads.valueChanged.connect(self._on_change)
        grid.addWidget(self.chapter_threads, 0, 3)
        grid.setColumnStretch(4, 1)

        self.open_after = QCheckBox("下载完成后自动打开所在文件夹")
        self.open_after.toggled.connect(self._on_change)
        self.skip_completed = QCheckBox("跳过已经下载完成的章节")
        self.skip_completed.toggled.connect(self._on_change)
        self.confirm_batch = QCheckBox("批量下载前显示确认提示")
        self.confirm_batch.toggled.connect(self._on_change)
        checks = QHBoxLayout()
        checks.setSpacing(22)
        checks.addWidget(self.open_after)
        checks.addWidget(self.skip_completed)
        checks.addWidget(self.confirm_batch)
        checks.addStretch(1)

        layout.addLayout(grid)
        layout.addLayout(checks)
        return card

    def _build_reading_card(self) -> QWidget:
        card, layout = self._section_card(
            "book", "阅读设置", "在线阅读与本地阅读分别设置，修改后自动保存"
        )

        mode_row = QHBoxLayout()
        mode_row.setSpacing(12)
        mode_row.addWidget(label("默认阅读模式", "muted"))
        self.reader_mode = SegmentedControl([("连贯滚动", "strip"), ("单图翻页", "page")])
        self.reader_mode.changed.connect(self._on_change)
        mode_row.addWidget(self.reader_mode)
        mode_row.addWidget(
            label("阅读界面顶部也可随时切换；翻页模式支持左右键与点击左右半区翻页", "dim", wrap=True),
            1,
        )
        layout.addLayout(mode_row)
        layout.addWidget(divider())

        online_row = QHBoxLayout()
        online_row.setSpacing(20)
        online_row.addWidget(label("在线阅读", "muted"), 0, Qt.AlignTop)
        online_box = QVBoxLayout()
        online_box.setSpacing(5)
        self.online_model = QComboBox()
        self.online_model.addItem("不使用模型", "none")
        for key in MODEL_ORDER:
            self.online_model.addItem(model_label(key), key)
        self.online_model.setMinimumWidth(238)
        self.online_model.currentIndexChanged.connect(self._on_online_model_changed)
        model_row = QHBoxLayout()
        model_row.setSpacing(10)
        model_row.addWidget(self.online_model)
        model_row.addWidget(label("倍率", "muted"))
        self.online_scale = QComboBox()
        self.online_scale.setFixedWidth(78)
        self.online_scale.setToolTip("在线阅读超分倍率，默认最高 4×")
        self.online_scale.currentIndexChanged.connect(self._on_online_scale_changed)
        model_row.addWidget(self.online_scale)
        model_row.addStretch(1)
        online_box.addLayout(model_row)
        online_box.addWidget(
            label(
                "可按模型支持的倍率（2× / 3× / 4×）设置，默认最高 4×；"
                "选择“不使用模型”时直接加载原图。",
                "dim",
                wrap=True,
            )
        )
        online_row.addLayout(online_box, 1)
        layout.addLayout(online_row)

        layout.addWidget(divider())

        local_row = QHBoxLayout()
        local_row.setSpacing(20)
        local_row.addWidget(label("本地阅读", "muted"), 0, Qt.AlignTop)
        local_box = QVBoxLayout()
        local_box.setSpacing(10)
        self.ai_upscale = QCheckBox("启用 AI 实时超分（需要 GPU / Vulkan）")
        self.ai_upscale.toggled.connect(self._on_change)
        local_box.addWidget(self.ai_upscale)
        local_controls = QHBoxLayout()
        local_controls.setSpacing(12)
        local_controls.addWidget(label("模型", "muted"))
        self.ai_model = QComboBox()
        for key in MODEL_ORDER:
            self.ai_model.addItem(model_label(key), key)
        self.ai_model.setMinimumWidth(238)
        self.ai_model.currentIndexChanged.connect(self._on_ai_model_changed)
        local_controls.addWidget(self.ai_model)
        local_controls.addSpacing(6)
        local_controls.addWidget(label("倍率", "muted"))
        self.ai_scale = QComboBox()
        self.ai_scale.setFixedWidth(78)
        self.ai_scale.currentIndexChanged.connect(self._on_change)
        local_controls.addWidget(self.ai_scale)
        local_controls.addWidget(label("分块", "muted"))
        self.ai_tile = QComboBox()
        for text, value in (("自动", 0), ("128", 128), ("256", 256), ("512", 512), ("1024", 1024)):
            self.ai_tile.addItem(text, value)
        self.ai_tile.setFixedWidth(88)
        self.ai_tile.currentIndexChanged.connect(self._on_change)
        local_controls.addWidget(self.ai_tile)
        self.ai_tta = QCheckBox("TTA（更慢，质量更高）")
        self.ai_tta.toggled.connect(self._on_change)
        local_controls.addWidget(self.ai_tta)
        local_controls.addStretch(1)
        local_box.addLayout(local_controls)
        local_row.addLayout(local_box, 1)
        layout.addLayout(local_row)
        return card

    def _build_gallery_card(self) -> QWidget:
        from ..gallery.rule_loader import bundled_rules_dir, user_rules_dir
        self._bundled_rules_dir = bundled_rules_dir
        self._user_rules_dir = user_rules_dir
        card, layout = self._section_card(
            "grid", "图库设置", "多站点图库的下载目录、全站中文标签词库与站点规则"
        )
        row = QHBoxLayout()
        row.setSpacing(8)
        self.gallery_path_edit = QLineEdit()
        self.gallery_path_edit.setPlaceholderText("图库下载保存目录")
        self.gallery_path_edit.setMinimumHeight(42)
        self.gallery_path_edit.editingFinished.connect(self.save)
        browse = text_button("浏览…", "folder", cls="soft")
        browse.clicked.connect(self._choose_gallery_dir)
        open_dir = text_button("打开", "external", cls="ghost")
        open_dir.clicked.connect(self._open_gallery_dir)
        row.addWidget(self.gallery_path_edit, 1)
        row.addWidget(browse)
        row.addWidget(open_dir)
        layout.addLayout(row)
        layout.addWidget(
            label("文件名固定为「作品ID.扩展名」，默认按站点分子目录隔离。", "dim", wrap=True)
        )

        options = QHBoxLayout()
        options.setSpacing(16)
        self.gallery_group_site = QCheckBox("按站点分文件夹")
        self.gallery_group_site.toggled.connect(self._on_change)
        self.gallery_overwrite = QCheckBox("覆盖同名文件")
        self.gallery_overwrite.toggled.connect(self._on_change)
        self.gallery_auto_verify = QCheckBox("自动打开验证窗")
        self.gallery_auto_verify.toggled.connect(self._on_change)
        self.gallery_auto_cookie = QCheckBox("自动获取并保存验证 Cookie")
        self.gallery_auto_cookie.setToolTip(
            "验证通过后自动回写 Cookie 与 UA；内置浏览器不可用时自动从系统浏览器导入"
        )
        self.gallery_auto_cookie.toggled.connect(self._on_change)
        options.addWidget(self.gallery_group_site)
        options.addWidget(self.gallery_overwrite)
        options.addWidget(self.gallery_auto_verify)
        options.addWidget(self.gallery_auto_cookie)
        options.addWidget(label("下载并发", "muted"))
        self.gallery_threads = QSpinBox()
        self.gallery_threads.setRange(1, 6)
        self.gallery_threads.setFixedWidth(92)
        self.gallery_threads.valueChanged.connect(self._on_change)
        options.addWidget(self.gallery_threads)
        options.addWidget(label("缩略图并发", "muted"))
        self.thumb_threads = QSpinBox()
        self.thumb_threads.setRange(2, 32)
        self.thumb_threads.setFixedWidth(92)
        self.thumb_threads.valueChanged.connect(self._on_change)
        options.addWidget(self.thumb_threads)
        options.addStretch(1)
        layout.addLayout(options)

        tags_row = QHBoxLayout()
        tags_row.setSpacing(9)
        tags_row.addWidget(label("中文标签词库（全站生效）", "muted"))
        self.tags_status = label("", "dim")
        tags_row.addWidget(self.tags_status)
        tags_row.addStretch(1)
        import_tags = text_button("导入词库", "folder", cls="soft")
        import_tags.clicked.connect(self._import_tags)
        reload_tags = text_button("重新加载", "refresh", cls="ghost")
        reload_tags.clicked.connect(self._reload_tags)
        tags_row.addWidget(import_tags)
        tags_row.addWidget(reload_tags)
        layout.addLayout(tags_row)

        rules_row = QHBoxLayout()
        rules_row.setSpacing(9)
        rules_row.addWidget(label("站点规则", "muted"))
        self.rules_status = label("", "dim")
        rules_row.addWidget(self.rules_status)
        rules_row.addStretch(1)
        open_rules = text_button("打开目录", "external", cls="ghost")
        open_rules.clicked.connect(self._open_rules_dir)
        reload_rules = text_button("重载规则", "refresh", cls="soft")
        reload_rules.clicked.connect(self._reload_rules)
        rules_row.addWidget(open_rules)
        rules_row.addWidget(reload_rules)
        layout.addLayout(rules_row)

        site_row = QHBoxLayout()
        site_row.setSpacing(9)
        site_row.addWidget(label("站点启用", "muted"))
        self.gallery_site_mode = QComboBox()
        for text, value in (("全部启用", "all"), ("仅白名单", "whitelist"), ("黑名单屏蔽", "blacklist")):
            self.gallery_site_mode.addItem(text, value)
        self.gallery_site_mode.setFixedWidth(124)
        self.gallery_site_mode.currentIndexChanged.connect(self._on_change)
        site_row.addWidget(self.gallery_site_mode)
        self.gallery_site_filter = QLineEdit()
        self.gallery_site_filter.setPlaceholderText("站点 ID，逗号分隔，例如 yande,danbooru")
        self.gallery_site_filter.editingFinished.connect(self.save)
        site_row.addWidget(self.gallery_site_filter, 1)
        layout.addLayout(site_row)
        return card

    def _build_account_card(self) -> QWidget:
        card, layout = self._section_card(
            "user", "JM 账号", "登录后可查看个人收藏夹；只保存登录 Cookie"
        )
        row = QHBoxLayout()
        row.setSpacing(12)
        self.account_avatar = Avatar("J", 44)
        row.addWidget(self.account_avatar)
        col = QVBoxLayout()
        col.setSpacing(1)
        self.account_name = label("未登录", "h3")
        self.account_meta = label("登录 JM 账号以同步收藏夹", "dim")
        col.addWidget(self.account_name)
        col.addWidget(self.account_meta)
        row.addLayout(col)
        row.addStretch(1)
        self.checkin_btn = text_button("每日签到", "check", cls="soft")
        self.checkin_btn.setToolTip("执行 JM 账号每日签到")
        self.checkin_btn.clicked.connect(
            lambda: self.ctx.window.run_checkin(manual=True)
        )
        row.addWidget(self.checkin_btn)
        self.login_btn = text_button("登录 JM", "login", cls="primary")
        self.login_btn.clicked.connect(self.ctx.login)
        self.logout_btn = text_button("退出登录", "logout", cls="ghost")
        self.logout_btn.clicked.connect(self._logout)
        row.addWidget(self.login_btn)
        row.addWidget(self.logout_btn)
        layout.addLayout(row)
        auto_row = QHBoxLayout()
        self.auto_checkin = QCheckBox("登录后每日自动签到")
        self.auto_checkin.setToolTip(
            "登录状态下每天首次启动时自动签到，已签到不会重复提交"
        )
        self.auto_checkin.toggled.connect(self._on_change)
        auto_row.addWidget(self.auto_checkin)
        auto_row.addStretch(1)
        layout.addLayout(auto_row)
        return card

    def refresh_proxy_status(self) -> None:
        """Refresh the "当前线路" row after an automatic proxy switch."""
        if self.proxy_value is None:
            return
        try:
            self.proxy_value.setText(self.ctx.proxy.describe() if self.ctx.proxy else "直连")
        except Exception:
            pass

    def refresh_account_status(self) -> None:
        self._update_account()

    def _build_about_card(self) -> QWidget:
        card, layout = self._section_card(
            "info", "关于与维护", "棱镜图库 PrismPic · 简洁轻快的 Windows 漫画客户端"
        )
        grid = QGridLayout()
        grid.setHorizontalSpacing(20)
        grid.setVerticalSpacing(8)
        try:
            proxy_text = self.ctx.proxy.config().describe() if self.ctx.proxy else "直连"
        except Exception:
            proxy_text = "跟随系统代理"
        rows = [
            ("软件版本", f"v{APP_VERSION}"),
            ("数据目录", str(DATA_DIR)),
            ("网络模式", "自动选择可用域名 · 跟随系统代理"),
            ("当前线路", proxy_text),
        ]
        for index, (name, value) in enumerate(rows):
            grid.addWidget(label(name, "dim"), index, 0)
            val = label(value, "muted")
            val.setTextInteractionFlags(Qt.TextSelectableByMouse)
            grid.addWidget(val, index, 1)
            if name == "当前线路":
                self.proxy_value = val
        grid.setColumnStretch(1, 1)
        layout.addLayout(grid)
        actions = QHBoxLayout()
        actions.setSpacing(8)
        open_data = text_button("打开数据目录", "folder", cls="ghost")
        open_data.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(DATA_DIR))))
        clear_cache = text_button("清除封面缓存", "trash", cls="ghost")
        clear_cache.clicked.connect(self._clear_cache)
        github = text_button("项目主页", "external", cls="ghost")
        github.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl(UPDATE_RELEASES_URL))
        )
        actions.addWidget(open_data)
        actions.addWidget(clear_cache)
        actions.addWidget(github)
        actions.addStretch(1)
        self.cache_label = label("", "dim")
        actions.addWidget(self.cache_label)
        layout.addLayout(actions)

        update_row = QHBoxLayout()
        update_row.setSpacing(8)
        self.update_auto = QCheckBox("启动时自动检查更新（每 24 小时）")
        self.update_auto.setChecked(bool(self.ctx.settings.get("update_check_auto", True)))
        self.update_auto.toggled.connect(self._on_change)
        update_row.addWidget(self.update_auto)
        update_row.addStretch(1)
        self.update_status_label = label("", "dim")
        update_row.addWidget(self.update_status_label)
        self.check_update_btn = text_button("检查更新", "refresh", cls="primary")
        self.check_update_btn.clicked.connect(self._check_update)
        update_row.addWidget(self.check_update_btn)
        layout.addLayout(update_row)

        disclaimer = label(
            "本软件仅供个人学习与备份使用，请遵守当地法律法规及作品版权。",
            "dim",
        )
        disclaimer.setWordWrap(True)
        layout.addWidget(disclaimer)
        return card

    # ------------------------------------------------------------------
    def _sync_ai_scales(self) -> None:
        key = str(self.ai_model.currentData() or "")
        spec = MODEL_SPECS.get(key)
        current = self.ai_scale.currentData()
        self.ai_scale.blockSignals(True)
        self.ai_scale.clear()
        for value in (spec.scales if spec else (2, 3, 4)):
            self.ai_scale.addItem(f"{value}×", value)
        index = self.ai_scale.findData(current)
        self.ai_scale.setCurrentIndex(max(0, index))
        self.ai_scale.blockSignals(False)

    def _on_ai_model_changed(self, *_args) -> None:
        self._sync_ai_scales()
        self.ctx.settings.set("ai_model", str(self.ai_model.currentData() or ""))
        self._on_change()

    def _sync_online_scales(self) -> None:
        key = str(self.online_model.currentData() or "none")
        spec = MODEL_SPECS.get(key)
        current = self.online_scale.currentData()
        self.online_scale.blockSignals(True)
        self.online_scale.clear()
        if spec is not None:
            for value in spec.scales:
                self.online_scale.addItem(f"{value}×", value)
            index = self.online_scale.findData(current)
            if index < 0:
                # Default to the highest available scale (4×).
                index = self.online_scale.findData(max(spec.scales))
            self.online_scale.setCurrentIndex(max(0, index))
        self.online_scale.setEnabled(spec is not None)
        self.online_scale.blockSignals(False)

    def _on_online_model_changed(self, *_args) -> None:
        if self._loading:
            return
        self._sync_online_scales()
        model = str(self.online_model.currentData() or "none")
        self.ctx.settings.set(
            "online_sr_mode", "original" if model == "none" else "sr", save=False
        )
        self._on_change()

    def _on_online_scale_changed(self, *_args) -> None:
        if self._loading:
            return
        self._on_change()

    def _load_values(self) -> None:
        settings = self.ctx.settings
        self.path_edit.setText(str(settings.download_dir))
        self.path_hint.setText(f"目录不存在时会自动创建 · 当前格式下每个章节独立成包")
        self.set_format(settings.format, save=False)
        self.image_threads.setValue(int(settings.get("image_threads", 4)))
        self.chapter_threads.setValue(int(settings.get("chapter_threads", 2)))
        self.open_after.setChecked(bool(settings.get("open_after_download", False)))
        self.skip_completed.setChecked(bool(settings.get("skip_completed", True)))
        self.confirm_batch.setChecked(bool(settings.get("confirm_batch", True)))
        self.domain_auto.setChecked(
            bool(settings.get("jm_domain_auto_detect", True))
        )
        self.auto_checkin.setChecked(bool(settings.get("jm_auto_checkin", True)))
        self.refresh_domains_status()
        self.reader_mode.blockSignals(True)
        self.reader_mode.set_value(str(settings.get("reader_mode", "strip") or "strip"))
        self.reader_mode.blockSignals(False)
        self._load_ai_values()
        self._load_gallery_values()
        self._update_account()
        self._update_cache_label()
        self.update_auto.setChecked(bool(settings.get("update_check_auto", True)))
        self._update_update_status()

    def _load_ai_values(self) -> None:
        settings = self.ctx.settings
        self.ai_upscale.blockSignals(True)
        self.ai_upscale.setChecked(bool(settings.get("ai_upscale", True)))
        self.ai_upscale.blockSignals(False)
        model = str(settings.get("ai_model", "realesrgan_x4plus_anime_6B"))
        self.ai_model.blockSignals(True)
        self.ai_model.setCurrentIndex(max(0, self.ai_model.findData(model)))
        self.ai_model.blockSignals(False)
        self._sync_ai_scales()
        self.ai_scale.blockSignals(True)
        self.ai_scale.setCurrentIndex(max(0, self.ai_scale.findData(int(settings.get("ai_scale", 2) or 2))))
        self.ai_scale.blockSignals(False)
        self.ai_tile.blockSignals(True)
        self.ai_tile.setCurrentIndex(max(0, self.ai_tile.findData(int(settings.get("ai_tile", 0) or 0))))
        self.ai_tile.blockSignals(False)
        self.ai_tta.blockSignals(True)
        self.ai_tta.setChecked(bool(settings.get("ai_tta", False)))
        self.ai_tta.blockSignals(False)

        online_model = str(settings.get("online_sr_model", "realesrgan_x4plus_anime_6B"))
        if online_model != "none" and online_model not in MODEL_SPECS:
            online_model = "realesrgan_x4plus_anime_6B"
        self.online_model.blockSignals(True)
        self.online_model.setCurrentIndex(max(0, self.online_model.findData(online_model)))
        self.online_model.blockSignals(False)
        self._sync_online_scales()
        scale = int(settings.get("online_sr_scale", 4) or 4)
        index = self.online_scale.findData(scale)
        if index < 0:
            spec = MODEL_SPECS.get(online_model)
            index = self.online_scale.findData(max(spec.scales)) if spec else 0
        self.online_scale.blockSignals(True)
        self.online_scale.setCurrentIndex(max(0, index))
        self.online_scale.blockSignals(False)

    def _update_account(self) -> None:
        profile = self.ctx.service.profile
        logged = self.ctx.service.is_logged_in
        if logged and profile:
            self.account_avatar.set_text(profile.initial)
            self.account_name.setText(profile.display_name)
            self.account_meta.setText(f"UID {profile.uid} · 收藏 {profile.album_favorites:,} 部")
        elif logged:
            self.account_avatar.set_text("J")
            self.account_name.setText("JM 用户")
            self.account_meta.setText("已登录，点击收藏夹同步数据")
        else:
            self.account_avatar.set_text("J")
            self.account_name.setText("未登录")
            self.account_meta.setText("登录 JM 账号以同步收藏夹")
        self.login_btn.setVisible(not logged)
        self.logout_btn.setVisible(logged)
        self.checkin_btn.setVisible(bool(logged))
        if logged:
            last = str(self.ctx.settings.get("jm_last_checkin_date", "") or "")
            today = time.strftime("%Y-%m-%d")
            self.checkin_btn.setText("今日已签到" if last == today else "每日签到")

    def set_format(self, fmt: str, save: bool = True) -> None:
        fmt = fmt if fmt in FORMATS else "zip"
        for key, card in self._format_cards.items():
            card.set_selected(key == fmt)
        if save and not self._loading:
            self.ctx.settings.set("format", fmt)
            self._flash_saved()
        self.path_hint.setText(f"当前格式：{FORMATS[fmt]['title']} · 目录不存在时会自动创建")

    def _choose_dir(self) -> None:
        start = self.path_edit.text().strip() or str(self.ctx.settings.download_dir)
        selected = QFileDialog.getExistingDirectory(self, "选择下载目录", start)
        if selected:
            self.path_edit.setText(selected)
            self._on_change()

    def _open_dir(self) -> None:
        path = Path(self.path_edit.text().strip())
        try:
            path.mkdir(parents=True, exist_ok=True)
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
        except Exception as exc:
            self.ctx.toast(f"无法打开目录：{exc}", "error")

    def _on_change(self, *_args) -> None:
        if not self._loading:
            self.save()

    def save(self) -> None:
        path = self.path_edit.text().strip()
        if not path:
            self.ctx.toast("请选择下载目录", "warning")
            return
        settings = self.ctx.settings
        settings.update(
            {
                "download_dir": path,
                "image_threads": self.image_threads.value(),
                "chapter_threads": self.chapter_threads.value(),
                "open_after_download": self.open_after.isChecked(),
                "skip_completed": self.skip_completed.isChecked(),
                "confirm_batch": self.confirm_batch.isChecked(),
                "jm_auto_checkin": self.auto_checkin.isChecked(),
                "jm_domain_auto_detect": self.domain_auto.isChecked(),
                "ai_upscale": self.ai_upscale.isChecked(),
                "ai_model": str(self.ai_model.currentData() or "realesrgan_x4plus_anime_6B"),
                "ai_scale": int(self.ai_scale.currentData() or 2),
                "ai_tile": int(self.ai_tile.currentData() or 0),
                "ai_tta": self.ai_tta.isChecked(),
                "online_sr_model": str(self.online_model.currentData() or "none"),
                "online_sr_scale": int(self.online_scale.currentData() or 4),
                "reader_mode": str(self.reader_mode.value() or "strip"),
                "gallery_download_dir": self.gallery_path_edit.text().strip() or str(settings.download_dir),
                "gallery_group_by_site": self.gallery_group_site.isChecked(),
                "gallery_overwrite_existing": self.gallery_overwrite.isChecked(),
                "gallery_auto_verify": self.gallery_auto_verify.isChecked(),
                "gallery_auto_cookie": self.gallery_auto_cookie.isChecked(),
                "gallery_download_threads": int(self.gallery_threads.value()),
                "gallery_thumb_threads": int(self.thumb_threads.value()),
                "gallery_site_mode": str(self.gallery_site_mode.currentData() or "all"),
                "gallery_site_filter": self.gallery_site_filter.text().strip(),
                "update_check_auto": self.update_auto.isChecked(),
            }
        )
        self._flash_saved()

    def _load_gallery_values(self) -> None:
        settings = self.ctx.settings
        self.gallery_path_edit.setText(
            str(settings.get("gallery_download_dir") or default_gallery_download_dir())
        )
        for widget, key, default in (
            (self.gallery_group_site, "gallery_group_by_site", True),
            (self.gallery_overwrite, "gallery_overwrite_existing", False),
            (self.gallery_auto_verify, "gallery_auto_verify", True),
            (self.gallery_auto_cookie, "gallery_auto_cookie", True),
        ):
            widget.blockSignals(True)
            widget.setChecked(bool(settings.get(key, default)))
            widget.blockSignals(False)
        self.gallery_threads.blockSignals(True)
        self.gallery_threads.setValue(int(settings.get("gallery_download_threads", 3) or 3))
        self.gallery_threads.blockSignals(False)
        self.thumb_threads.blockSignals(True)
        self.thumb_threads.setValue(int(settings.get("gallery_thumb_threads", 12) or 12))
        self.thumb_threads.blockSignals(False)
        self.gallery_site_mode.blockSignals(True)
        self.gallery_site_mode.setCurrentIndex(
            max(0, self.gallery_site_mode.findData(settings.get("gallery_site_mode", "all")))
        )
        self.gallery_site_mode.blockSignals(False)
        self.gallery_site_filter.setText(str(settings.get("gallery_site_filter", "") or ""))
        self._update_tags_status()
        self._update_rules_status()

    # -- gallery settings helpers --------------------------------------
    def _choose_gallery_dir(self) -> None:
        start = self.gallery_path_edit.text().strip() or str(default_gallery_download_dir())
        selected = QFileDialog.getExistingDirectory(self, "选择图库下载目录", start)
        if selected:
            self.gallery_path_edit.setText(selected)
            self._on_change()

    def _open_gallery_dir(self) -> None:
        raw = self.gallery_path_edit.text().strip()
        path = Path(raw) if raw else default_gallery_download_dir()
        try:
            path.mkdir(parents=True, exist_ok=True)
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
        except Exception as exc:
            self.ctx.toast(f"无法打开图库下载目录：{exc}", "error")

    def _update_tags_status(self) -> None:
        from ..gallery.tags_cn import shared_tag_store

        store = shared_tag_store(self.ctx.settings)
        if store.count:
            self.tags_status.setText(f"{store.count:,} 条 · 全站生效")
            self.tags_status.setToolTip(
                f"首页 / 详情 / 搜索 / 图库 / Cosplay / 查看器共享此词库\n"
                f"文件：{store.path or ''}"
            )
        elif store.error:
            self.tags_status.setText("未加载")
            self.tags_status.setToolTip(f"{store.error}\n将 all_tags_cn.json 放入数据目录即可全站生效")
        else:
            self.tags_status.setText("加载中…")

    def _import_tags(self) -> None:
        from ..gallery.tags_cn import shared_tag_store

        store = shared_tag_store(self.ctx.settings)
        selected, _filter = QFileDialog.getOpenFileName(
            self, "选择 all_tags_cn.json", "", "JSON 词库 (*.json);;所有文件 (*)"
        )
        if not selected:
            return
        count, message = store.import_file(Path(selected))
        if count:
            self.ctx.settings.set("gallery_tags_cn_path", str(store.path or ""))
            self.ctx.settings.save()
            self.ctx.toast(f"{message}，共 {count:,} 条，全站标签已同步更新", "success")
        else:
            self.ctx.toast(message, "error", 4000)
        self._update_tags_status()

    def _reload_tags(self) -> None:
        from ..gallery.tags_cn import shared_tag_store

        shared_tag_store(self.ctx.settings).reload()
        self._update_tags_status()
        self.ctx.toast("中文词库已重新加载，全站标签已同步更新", "success")

    def _update_rules_status(self) -> None:
        gallery = getattr(self.ctx, "gallery", None)
        if gallery is None:
            return
        try:
            count = len(gallery.sites())
        except Exception:
            count = 0
        try:
            target = gallery.registry.resolve_rule_target()
        except Exception:
            target = self._user_rules_dir()
        try:
            loaded_rules = len(gallery.registry.sources())
        except Exception:
            loaded_rules = 0
        self.rules_status.setText(f"{count} 个站点")
        self.rules_status.setToolTip(
            f"导入目标：{target}\n内置规则：{self._bundled_rules_dir()}\n"
            f"用户规则：{self._user_rules_dir()}\n当前从规则文件加载：{loaded_rules} 个站点"
        )

    def _open_rules_dir(self) -> None:
        try:
            target = self._user_rules_dir()
            gallery = getattr(self.ctx, "gallery", None)
            if gallery is not None:
                target = gallery.registry.resolve_rule_target()
            target.mkdir(parents=True, exist_ok=True)
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))
        except Exception as exc:
            self.ctx.toast(f"无法打开规则目录：{exc}", "error")

    def _reload_rules(self) -> None:
        gallery = getattr(self.ctx, "gallery", None)
        if gallery is None:
            return
        try:
            loaded, errors = gallery.registry.reload()
        except Exception as exc:
            self.ctx.toast(f"重载规则失败：{exc}", "error", 4000)
            return
        self._update_rules_status()
        try:
            self.ctx.window.gallery_page.reload_sites(reload_content=True)
        except Exception:
            pass
        if errors:
            self.ctx.toast(
                f"已加载 {loaded} 个站点，{len(errors)} 条规则失败：{errors[0]}",
                "warning", 4500,
            )
        else:
            self.ctx.toast(f"已重载 {loaded} 个站点规则", "success")

    def _flash_saved(self) -> None:
        self.save_state.setText("已自动保存")
        QTimer.singleShot(1600, lambda: self.save_state.setText(""))

    def _logout(self) -> None:
        if ConfirmDialog.ask(
            self.ctx.window,
            "退出登录",
            "退出后收藏夹将不可见，本地下载的文件不会受到影响。",
            "退出登录",
            danger=True,
        ):
            self.ctx.logout()
            self._update_account()

    def _update_cache_label(self) -> None:
        from ..config import COVER_CACHE_DIR

        try:
            from ..config import CACHE_DIR

            total = 0
            for folder in (COVER_CACHE_DIR, CACHE_DIR / "reader"):
                if folder.exists():
                    total += sum(p.stat().st_size for p in folder.rglob("*") if p.is_file())
            from ..download import format_size

            self.cache_label.setText(f"图片缓存 {format_size(total)}")
        except Exception:
            self.cache_label.setText("")

    def _clear_cache(self) -> None:
        from ..config import CACHE_DIR, COVER_CACHE_DIR
        from shutil import rmtree

        try:
            rmtree(COVER_CACHE_DIR, ignore_errors=True)
            rmtree(CACHE_DIR / "reader", ignore_errors=True)
            COVER_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            from ..covers import CoverLoader

            CoverLoader.instance().clear_memory_cache()
            self._update_cache_label()
            self.ctx.toast("图片缓存已清除", "success")
        except Exception as exc:
            self.ctx.toast(f"清除缓存失败：{exc}", "error")

    def on_show(self) -> None:
        was_loading = self._loading
        self._loading = True
        self._load_ai_values()
        self._loading = was_loading
        self._update_account()
        self.refresh_domains_status()
        self._update_cache_label()
        self._update_update_status()

    def _update_update_status(self) -> None:
        last = float(self.ctx.settings.get("update_last_check_at", 0) or 0)
        if last > 0:
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(last))
            self.update_status_label.setText(f"上次检查：{stamp}")
        else:
            self.update_status_label.setText("尚未检查")

    def _check_update(self) -> None:
        self.check_update_btn.setEnabled(False)
        self.check_update_btn.setText("检查中…")
        self.ctx.window.run_update_check(manual=True)
        poll = getattr(self, "_update_poll", None)
        if poll is not None:
            poll.stop()
        poll = QTimer(self)
        poll.setInterval(400)
        state = {"ticks": 0}

        def tick() -> None:
            state["ticks"] += 1
            busy = bool(getattr(self.ctx.window, "_update_check_busy", False))
            if not busy or state["ticks"] >= 60:
                poll.stop()
                self._restore_update_button()

        poll.timeout.connect(tick)
        self._update_poll = poll
        poll.start()

    def _restore_update_button(self) -> None:
        try:
            window = self.ctx.window
            busy = bool(getattr(window, "_update_check_busy", False))
            self.check_update_btn.setEnabled(not busy)
            self.check_update_btn.setText("检查中…" if busy else "检查更新")
            if not busy:
                self._update_update_status()
        except Exception:
            self.check_update_btn.setEnabled(True)
            self.check_update_btn.setText("检查更新")
