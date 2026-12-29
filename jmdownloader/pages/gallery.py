"""Gallery page: site switcher, tag search, waterfall and the viewer."""
from __future__ import annotations

import logging
from dataclasses import replace

from PySide6.QtCore import QFileSystemWatcher, QSignalBlocker, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QGuiApplication, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QMenu,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..config import GALLERY_RULES_DIR
from ..context import AppContext
from ..gallery.downloads import format_size
from ..gallery.errors import CapabilityUnavailable, GalleryError, SiteChallengeError
from ..gallery.models import (
    BatchResult,
    GalleryPost,
    SearchQuery,
)
from ..theme import icon
from ..widgets.base import Spinner, icon_button, label, text_button
from ..widgets.feedback import EmptyState
from ..widgets.gallery_cards import GalleryCard
from ..widgets.home_filter import SiteChipRow
from ..widgets.masonry import MasonryLayout
from ..widgets.viewer import GalleryViewerDialog
from ..workers import run_async

log = logging.getLogger(__name__)

COLUMN_OPTIONS = (("自动", 0), ("2 列", 2), ("3 列", 3), ("4 列", 4), ("5 列", 5), ("6 列", 6))
BATCH_SIZE = 40


class GalleryPage(QWidget):
    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.gallery = ctx.gallery
        self._site_id = self.gallery.registry.default_site_id()
        self._mode = "latest"
        self._query = ""
        self._queue: list[GalleryPost] = []
        self._next_page = 1
        self._adapter_has_more = True
        self._has_more = True
        self._loading = False
        self._token = 0
        self._total = 0
        self._posts: list[GalleryPost] = []
        self._cards: list[GalleryCard] = []
        self._dirty_cards: set[GalleryCard] = set()
        self._viewer: GalleryViewerDialog | None = None
        self._initialized = False
        self._batch_ids: set[str] = set()
        self._batch_total = 0
        self._batch_done = 0
        self._batch_failed = 0
        self._batch_skipped = 0
        self._auto_verified: set[str] = set()
        self._download_verify_sites: set[str] = set()
        self._last_challenge: tuple[str, int, str] | None = None
        self._verifying = False
        self._verified_pending = ""
        self._immersive = False
        self._immersive_saved: dict[QWidget, bool] = {}
        self._immersive_sidebar: bool | None = None
        self._immersive_topbar: bool | None = None
        self._immersive_margins = None
        self._last_scroll_y = 0
        self._build()
        for sequence in ("F11", "F9"):
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(self.toggle_immersive)
        self._connect_downloads()
        self.gallery.tags.ready.connect(self._on_tags_ready)
        self.gallery.tags.ensure_loaded(background=True)
        # One coalesced, column-local relayout for cards whose thumbnail
        # changed the aspect ratio.  No full-page reflow per image.
        self._relayout_timer = QTimer(self)
        self._relayout_timer.setSingleShot(True)
        self._relayout_timer.setInterval(0)
        self._relayout_timer.timeout.connect(self._flush_card_relayout)
        # Coalesced viewport-priority scheduling for expensive full-size
        # thumbnail upgrades (needed by sites whose list preview is tiny).
        self._upgrade_timer = QTimer(self)
        self._upgrade_timer.setSingleShot(True)
        self._upgrade_timer.setInterval(120)
        self._upgrade_timer.timeout.connect(self._upgrade_visible_cards)
        self._retry_timer = QTimer(self)
        self._retry_timer.setSingleShot(True)
        self._retry_timer.setInterval(3000)
        self._retry_timer.timeout.connect(self._upgrade_visible_cards)
        try:
            self.gallery.thumbs.batch_finished.connect(self._on_thumb_batch)
        except Exception:
            pass
        self._rules_timer = QTimer(self)
        self._rules_timer.setSingleShot(True)
        self._rules_timer.setInterval(700)
        self._rules_timer.timeout.connect(self._on_rules_changed)
        self._rules_watcher = QFileSystemWatcher(self)
        self._rules_watcher.directoryChanged.connect(self._schedule_rules_reload)
        self._rules_watcher.fileChanged.connect(self._schedule_rules_reload)
        self._install_rules_watcher()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        self.outer_layout = outer
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # Top two rows mirror the home filter panel: horizontal site buttons
        # above compact gallery controls.  Search lives in the shared top bar
        # at the exact same position as on the home page.
        self.top_panel = QFrame()
        self.top_panel.setObjectName("TopBar")
        panel_layout = QVBoxLayout(self.top_panel)
        panel_layout.setContentsMargins(20, 6, 20, 6)
        panel_layout.setSpacing(2)

        site_row = QHBoxLayout()
        site_row.setContentsMargins(0, 0, 0, 0)
        site_row.setSpacing(8)
        caption_site = label("站点", "dim")
        caption_site.setFixedWidth(34)
        site_row.addWidget(caption_site)
        self.site_bar = SiteChipRow(self.top_panel)
        self.site_bar.selection_changed.connect(self._switch_site)
        site_row.addWidget(self.site_bar, 1)
        panel_layout.addLayout(site_row)

        control_row = QHBoxLayout()
        control_row.setContentsMargins(0, 0, 0, 0)
        control_row.setSpacing(10)
        self.safe_check = QCheckBox("安全模式")
        self.safe_check.setToolTip("只显示站点分级为安全的作品")
        self.safe_check.toggled.connect(self._on_safe_changed)
        control_row.addWidget(self.safe_check)

        self.columns_combo = QComboBox()
        self.columns_combo.setFixedWidth(92)
        self.columns_combo.setToolTip("瀑布流列数")
        for text, value in COLUMN_OPTIONS:
            self.columns_combo.addItem(text, value)
        self.columns_combo.currentIndexChanged.connect(self._on_columns_changed)
        control_row.addWidget(self.columns_combo)

        self.refresh_btn = text_button("刷新", "refresh", cls="ghost", icon_size=14)
        self.refresh_btn.setToolTip("重新加载当前站点")
        self.refresh_btn.clicked.connect(self._reload)
        control_row.addWidget(self.refresh_btn)

        self.verify_btn = icon_button(
            "shield", "站点人机验证", size=15, button_size=32, cls="ghost"
        )
        self.verify_btn.clicked.connect(self._manual_verify)
        control_row.addWidget(self.verify_btn)

        self.batch_toggle = text_button("多选", "check", cls="ghost", icon_size=14)
        self.batch_toggle.setCheckable(True)
        self.batch_toggle.setToolTip("开启后可批量下载所选作品")
        self.batch_toggle.toggled.connect(self._toggle_batch_bar)
        control_row.addWidget(self.batch_toggle)

        control_row.addStretch(1)
        self.count_label = label("准备加载…", "dim")
        control_row.addWidget(self.count_label)
        self.thumb_status = label("", "dim")
        self.thumb_status.setToolTip("缩略图批次耗时")
        control_row.addWidget(self.thumb_status)
        self.status_widgets = (self.count_label, self.thumb_status)
        panel_layout.addLayout(control_row)
        outer.addWidget(self.top_panel)

        batch = QFrame()
        self.batch_bar = batch
        batch.setProperty("card", "soft")
        bl = QHBoxLayout(batch)
        bl.setContentsMargins(12, 7, 12, 7)
        bl.setSpacing(9)
        self.multi_check = QCheckBox("多选模式")
        self.multi_check.setToolTip("开启后点击卡片右上角勾选，可批量下载原图")
        self.multi_check.toggled.connect(self._set_multi_select)
        bl.addWidget(self.multi_check)
        self.selection_label = label("未选择作品", "muted")
        bl.addWidget(self.selection_label)
        bl.addStretch(1)
        self.download_status = label("", "dim")
        bl.addWidget(self.download_status)
        self.select_all_btn = text_button("全选已加载", "check", cls="ghost", icon_size=13)
        self.select_all_btn.clicked.connect(self._select_all)
        self.clear_selection_btn = text_button("清空选择", None, cls="ghost")
        self.clear_selection_btn.clicked.connect(self._clear_selection)
        self.batch_download_btn = text_button("下载所选", "download", cls="primary", icon_size=14)
        self.batch_download_btn.setEnabled(False)
        self.batch_download_menu = QMenu(self.batch_download_btn)
        for label_text, variant in (
            ("下载原文件", "file"),
            ("下载大图", "sample"),
            ("下载缩略图", "thumb"),
        ):
            action = self.batch_download_menu.addAction(label_text)
            action.triggered.connect(
                lambda _checked=False, v=variant: self._download_selected(v)
            )
        self.batch_download_btn.setMenu(self.batch_download_menu)
        self.open_gallery_dir_btn = icon_button(
            "folder", "打开图库下载目录", size=14, button_size=32
        )
        self.open_gallery_dir_btn.clicked.connect(self._open_gallery_dir)
        for widget in (
            self.select_all_btn,
            self.clear_selection_btn,
            self.batch_download_btn,
            self.open_gallery_dir_btn,
        ):
            bl.addWidget(widget)
        batch.hide()
        outer.addWidget(batch)

        self.banner = QFrame()
        self.banner.setProperty("card", "soft")
        bl = QHBoxLayout(self.banner)
        bl.setContentsMargins(12, 8, 12, 8)
        bl.setSpacing(10)
        self.banner_label = label("", "muted", wrap=True)
        bl.addWidget(self.banner_label, 1)
        self.banner_verify = text_button("打开验证", "shield", cls="soft")
        self.banner_verify.setToolTip("打开内置浏览器完成人机验证")
        self.banner_verify.clicked.connect(self._open_verification)
        self.banner_verify.hide()
        bl.addWidget(self.banner_verify)
        self.banner_action = text_button("重试", "refresh", cls="soft")
        self.banner_action.clicked.connect(self._retry_current)
        bl.addWidget(self.banner_action)
        self.banner.hide()
        outer.addWidget(self.banner)

        self.stack = QStackedWidget()
        self.stack.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.stack.addWidget(self._build_loading())
        self.stack.addWidget(self._build_empty())
        self.stack.addWidget(self._build_results())

        outer.addWidget(self.stack, 1)

        self.immersive_exit = icon_button(
            "minimize",
            "退出沉浸（F11 / Esc）",
            size=15,
            button_size=32,
            cls="soft",
        )
        self.immersive_exit.setParent(self)
        self.immersive_exit.setStyleSheet(
            "QPushButton { background: #FFFFFF;"
            " border: 1px solid #F5EBE4; border-radius: 9px; }"
            "QPushButton:hover { background: #FFF3EA;"
            " border-color: #E8843C; }"
        )
        self.immersive_exit.clicked.connect(lambda: self.set_immersive(False))
        self.immersive_exit.hide()

    def is_immersive(self) -> bool:
        return bool(self._immersive)

    def toggle_immersive(self) -> None:
        if not self.isVisible():
            return
        self.set_immersive(not self._immersive)

    def set_immersive(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if enabled == self._immersive:
            return
        win = self.window()
        if enabled:
            self._immersive = True
            self._immersive_saved = {
                widget: widget.isVisible()
                for widget in (self.top_panel, self.banner, self.batch_bar)
            }
            self._immersive_margins = self.outer_layout.contentsMargins()
            self._immersive_sidebar = (
                win.is_sidebar_visible()
                if hasattr(win, "is_sidebar_visible")
                else True
            )
            self._immersive_topbar = (
                win.topbar.isVisible() if hasattr(win, "topbar") else True
            )
            self.top_panel.hide()
            self.banner.hide()
            self.batch_bar.hide()
            self.outer_layout.setContentsMargins(8, 6, 8, 6)
            if hasattr(win, "topbar"):
                win.topbar.hide()
            if hasattr(win, "set_sidebar_visible"):
                win.set_sidebar_visible(False)
            self.immersive_exit.show()
            self._position_immersive_exit()
            self.immersive_exit.raise_()
            QTimer.singleShot(0, self._sync_canvas_height)
        else:
            self._immersive = False
            for widget, visible in self._immersive_saved.items():
                widget.setVisible(bool(visible))
            if self._immersive_margins is not None:
                self.outer_layout.setContentsMargins(self._immersive_margins)
            else:
                self.outer_layout.setContentsMargins(0, 0, 0, 0)
            if hasattr(win, "topbar"):
                if self._immersive_topbar is None or self._immersive_topbar:
                    win.topbar.show()
                else:
                    win.topbar.hide()
            if hasattr(win, "set_sidebar_visible"):
                win.set_sidebar_visible(
                    True
                    if self._immersive_sidebar is None
                    else self._immersive_sidebar
                )
            self.immersive_exit.hide()
            QTimer.singleShot(0, self._sync_canvas_height)

    def _position_immersive_exit(self) -> None:
        if not hasattr(self, "immersive_exit"):
            return
        self.immersive_exit.move(max(8, self.width() - 58), 8)
        if self._immersive:
            self.immersive_exit.raise_()

    def _on_scroll(self, value: int) -> None:
        """Hide the top panel on scroll down, reveal it on scroll up."""
        delta = value - self._last_scroll_y
        if abs(delta) >= 4:
            self._last_scroll_y = value
            if delta > 0 and value > 24:
                if self.top_panel.isVisible():
                    with QSignalBlocker(self.scroll.verticalScrollBar()):
                        self.top_panel.hide()
            elif delta < 0 and not self.top_panel.isVisible() and not self._immersive:
                with QSignalBlocker(self.scroll.verticalScrollBar()):
                    self.top_panel.show()
        self._maybe_load_more(value)
        self._schedule_visible_upgrade()

    def _schedule_visible_upgrade(self) -> None:
        if hasattr(self, "_upgrade_timer") and not self._upgrade_timer.isActive():
            self._upgrade_timer.start()

    def _upgrade_visible_cards(self) -> None:
        """Prioritise full-size upgrades for cards closest to viewport center.

        Slow hosts serving 1-2 MB originals cannot resolve a 40-card batch at
        once; scheduling by visibility keeps whatever the user is looking at
        sharp first and upgrades the rest as they scroll into view.
        """
        if not self._cards:
            return
        viewport_height = max(1, self.scroll.viewport().height())
        top = self.scroll.verticalScrollBar().value()
        center = top + viewport_height / 2.0
        low = top - viewport_height * 0.5
        high = top + viewport_height * 1.5
        candidates: list[tuple[float, GalleryCard]] = []
        retry_needed = False
        for card in self._cards:
            cy = card.y()
            ch = card.height()
            if cy + ch < low or cy > high:
                continue
            if card.allows_original:
                if card.can_retry_upgrade:
                    card.retry_upgrade()
                    retry_needed = True
                continue
            candidates.append((abs(cy + ch / 2.0 - center), card))
        candidates.sort(key=lambda item: item[0])
        for _, card in candidates[:16]:
            card.set_allow_original(True)
        if retry_needed and not self._retry_timer.isActive():
            self._retry_timer.start()

    def _build_loading(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setAlignment(Qt.AlignCenter)
        layout.setSpacing(12)
        self.spinner = Spinner(30)
        self.loading_label = label("正在加载图库…", "muted")
        layout.addWidget(self.spinner, 0, Qt.AlignHCenter)
        layout.addWidget(self.loading_label, 0, Qt.AlignHCenter)
        return page

    def _build_empty(self) -> QWidget:
        self.empty = EmptyState(
            "还没有可显示的作品",
            "换一个站点或标签试试；也可以直接浏览站点的最新作品。",
            icon_name="image",
            action_text="重新加载",
        )
        self.empty.action_clicked.connect(self._reload)
        return self.empty

    def _build_results(self) -> QWidget:
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.verticalScrollBar().valueChanged.connect(self._on_scroll)
        self.content = QWidget()
        self.content_layout = QVBoxLayout(self.content)
        self.content_layout.setContentsMargins(0, 0, 0, 10)
        self.content_layout.setSpacing(0)
        self.canvas = QWidget()
        self.canvas.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)
        self.masonry = MasonryLayout(
            self.canvas, columns=0, min_column_width=240, h_spacing=14, v_spacing=14
        )
        self.content_layout.addWidget(self.canvas)
        self.end_label = label("", "dim")
        self.end_label.setAlignment(Qt.AlignCenter)
        self.end_label.setMinimumHeight(38)
        self.content_layout.addWidget(self.end_label)
        self.content_layout.addStretch(1)
        self.scroll.setWidget(self.content)
        return self.scroll

    # ------------------------------------------------------------------
    # Lifecycle / state
    # ------------------------------------------------------------------
    def on_show(self) -> None:
        if not self._initialized:
            self._initialized = True
            self._restore_state()
            self._reload()
        win = self.window()
        edit = getattr(win, "search_edit", None)
        if edit is not None and edit.text().strip() != self._query:
            edit.setText(self._query)

    def _restore_state(self) -> None:
        settings = self.ctx.settings
        site_id = str(settings.get("gallery_site", self._site_id) or self._site_id)
        self._rebuild_site_list(site_id)
        self._query = str(settings.get("gallery_query", "") or "").strip()
        self.safe_check.blockSignals(True)
        self.safe_check.setChecked(bool(settings.get("gallery_safe_mode", True)))
        self.safe_check.blockSignals(False)
        columns = int(settings.get("gallery_columns", 0) or 0)
        column_index = self.columns_combo.findData(columns)
        self.columns_combo.blockSignals(True)
        self.columns_combo.setCurrentIndex(max(0, column_index))
        self.columns_combo.blockSignals(False)
        self.masonry.set_columns(int(self.columns_combo.currentData() or 0))
        self.masonry.set_min_column_width(
            int(settings.get("gallery_min_column_width", 240) or 240)
        )
        self._mode = "search" if self._query else "latest"

    def refresh_proxy_status(self) -> None:
        """Kept for the main window proxy polling hook."""

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    def _switch_site(self, site_id: str) -> None:
        site_id = str(site_id or "")
        if not site_id or site_id == self._site_id:
            return
        self._site_id = site_id
        self.ctx.settings.set("gallery_site", site_id)
        self.site_bar.set_selected(site_id)
        self._mode = "search" if self._query else "latest"
        self._reload()

    def start_search(self, text: str | None = None) -> None:
        """Triggered by the shared top search bar in gallery mode."""
        self._query = (text if text is not None else self._query).strip()
        self.ctx.settings.set("gallery_query", self._query)
        self._mode = "search" if self._query else "latest"
        self._reload()

    def _on_safe_changed(self, checked: bool) -> None:
        self.ctx.settings.set("gallery_safe_mode", bool(checked))
        self._reload()

    def _on_columns_changed(self, _index: int) -> None:
        columns = int(self.columns_combo.currentData() or 0)
        self.ctx.settings.set("gallery_columns", columns)
        self.masonry.set_columns(columns)
        # invalidate() alone does not re-run setGeometry when the canvas size
        # is unchanged; apply the new column width so cards can upgrade their
        # thumbnail resolution immediately.
        self.masonry.setGeometry(self.canvas.contentsRect())
        self._sync_canvas_height()

    def _retry_current(self) -> None:
        self.banner.hide()
        self._reload()

    # -- human verification ---------------------------------------------
    def _maybe_auto_verify(self) -> None:
        if not bool(self.ctx.settings.get("gallery_auto_verify", True)):
            return
        if self._verifying or self._site_id in self._auto_verified:
            return
        self._auto_verified.add(self._site_id)
        QTimer.singleShot(350, self._open_verification)

    def _open_verification(self) -> None:
        if self._verifying:
            return
        site_id = self._site_id
        challenge = self._last_challenge
        # Open the URL that actually returned the challenge (usually the API
        # endpoint), not the site homepage.  A homepage visit can succeed
        # without issuing cf_clearance, leaving the API request challenged.
        start_url = f"{self.gallery.adapter(site_id).base_url}/"
        if challenge is not None and challenge[0] == site_id and challenge[2]:
            start_url = challenge[2]
        self._verifying = True
        try:
            accepted = self.gallery.open_verification(
                site_id, self, start_url
            )
        finally:
            self._verifying = False
        if accepted:
            log.info(
                "verification accepted for %s; retrying gallery request",
                site_id,
            )
            self._verified_pending = site_id
            self.ctx.toast("验证 Cookie 已回写，正在重新请求…", "info", 3000)
            self._retry_after_verify()
        elif self.banner_label.text():
            self.banner.show()

    def _manual_verify(self) -> None:
        if not self._site_id:
            return
        # Keep the failing URL so manual verification opens the challenged API
        # endpoint rather than a homepage that may not issue cf_clearance.
        self._open_verification()

    def _retry_after_verify(self) -> None:
        challenge = self._last_challenge
        self._last_challenge = None
        self.banner_verify.hide()
        if challenge is None or challenge[0] != self._site_id:
            self._reload()
            return
        self._loading = False
        if self._posts or self._queue:
            self._load_batch()
        else:
            self._reload()

    # ------------------------------------------------------------------
    # Data loading (40-card batches)
    # ------------------------------------------------------------------
    def _reload(self) -> None:
        self._token += 1
        self._queue.clear()
        self._next_page = 1
        self._adapter_has_more = True
        self._has_more = True
        self._total = 0
        self._loading = False
        self._clear_cards()
        # A new site/search starts at the top. Do this after clearing the
        # cards so the old scroll range cannot clamp back to a lower position.
        self._reset_scroll()
        QTimer.singleShot(0, self._reset_scroll)
        self.banner.hide()
        self.count_label.setText("正在加载…")
        self.end_label.setText("")
        if not self.gallery.sites():
            self.stack.setCurrentIndex(1)
            self.count_label.setText("没有已启用的站点")
            self.empty.title_label.setText("没有已启用的站点")
            if self.empty.subtitle_label is not None:
                self.empty.subtitle_label.setText(
                    "请在图库设置中调整站点启用/禁用规则后重试。"
                )
            return
        self.stack.setCurrentIndex(0)
        self.spinner.start()
        self.loading_label.setText("正在加载图库…")
        self._load_batch()

    def _build_query(self, page: int) -> SearchQuery:
        return SearchQuery(
            tags=self._query,
            page=max(1, page),
            rating="safe" if self.safe_check.isChecked() else "all",
            sort="",
            period=str(self.ctx.settings.get("gallery_popular_period", "week") or "week"),
        )

    def _load_batch(self) -> None:
        if self._loading or not self._site_id:
            return
        needed = BATCH_SIZE - len(self._queue)
        if needed <= 0:
            self._append_from_queue()
            return
        if not self._adapter_has_more:
            if self._queue:
                self._append_from_queue()
            else:
                self._finish_waterfall()
            return
        self._loading = True
        token = self._token
        site_id = self._site_id
        mode = self._mode
        start_page = self._next_page
        query = self._build_query(start_page)
        run_async(
            self._fetch_batch,
            site_id,
            mode,
            query,
            start_page,
            needed,
            on_result=lambda result: self._on_batch_loaded(token, result),
            on_error=lambda message: self._on_failed(token, message),
            pool=self.gallery.pool,
        )

    def _fetch_batch(
        self,
        site_id: str,
        mode: str,
        query: SearchQuery,
        start_page: int,
        needed: int,
    ) -> BatchResult:
        posts: list[GalleryPost] = []
        page = max(1, int(start_page))
        has_more = True
        total = 0
        try:
            # A batch is capped at 40 visible cards; adapters with smaller page
            # sizes (wallhaven 24/page) are transparently combined here.
            for _ in range(4):
                page_result = self.gallery.fetch(
                    site_id, mode, replace(query, page=page)
                )
                items = list(page_result.posts)
                total = max(total, int(page_result.total or 0))
                posts.extend(items)
                has_more = bool(page_result.has_more)
                page = max(page, int(page_result.page or page)) + 1
                if not items:
                    has_more = False
                    break
                if len(posts) >= needed or not has_more:
                    break
            return BatchResult(
                posts=posts,
                next_page=page,
                has_more=has_more,
                total=total,
            )
        except SiteChallengeError as exc:
            return BatchResult(
                error=str(exc),
                challenge=True,
                url=exc.url,
                next_page=start_page,
                has_more=True,
            )
        except CapabilityUnavailable as exc:
            return BatchResult(error=str(exc), capability=True, next_page=start_page)
        except GalleryError as exc:
            return BatchResult(error=str(exc), next_page=start_page)
        except Exception as exc:
            log.debug("gallery batch fetch failed", exc_info=True)
            return BatchResult(error=f"加载失败：{exc}", next_page=start_page)

    def _on_batch_loaded(self, token: int, result: BatchResult) -> None:
        if token != self._token:
            return
        self._loading = False
        self.spinner.stop()
        status_code = 0
        diagnostics: dict = {}
        try:
            status_code = self.gallery.http.last_status(self._site_id)
            diagnostics = self.gallery.http.last_request_info(self._site_id)
        except Exception:
            status_code = 0
        log.info(
            "gallery batch result: site=%s url=%s status=%s ok=%s challenge=%s "
            "route=%s proxy=%s ua=%s cookies=%s posts=%d",
            self._site_id,
            diagnostics.get("url") or "-",
            status_code or "-",
            result.ok,
            result.challenge,
            diagnostics.get("route") or "-",
            diagnostics.get("proxy") or "-",
            (diagnostics.get("ua") or "-")[:70],
            ",".join(diagnostics.get("cookies") or []) or "-",
            len(result.posts),
        )
        if not result.ok:
            self._show_error(result.error or "加载失败", self._next_page)
            if result.challenge:
                self._last_challenge = (
                    self._site_id,
                    self._next_page,
                    result.url,
                )
                self.banner_verify.show()
                self._maybe_auto_verify()
                log.warning(
                    "gallery still challenged after verification: site=%s status=%s",
                    self._site_id,
                    status_code or "-",
                )
                just_verified = self._verified_pending == self._site_id
                self._verified_pending = ""
                route_text = diagnostics.get("route") or "未知"
                proxy_text = diagnostics.get("proxy") or ""
                route_label = (
                    f"{route_text} {proxy_text}".strip()
                    if route_text == "proxy"
                    else route_text
                )
                if just_verified:
                    message = (
                        "已验证并回写 Cookie，但服务端仍返回验证质询"
                        f"（HTTP {status_code or '?'}，线路：{route_label}）；"
                        "请重新完成验证或检查代理线路"
                    )
                else:
                    message = (
                        "服务端要求人机验证/鉴权"
                        f"（HTTP {status_code or '?'}，线路：{route_label}）；"
                        "请完成验证后重试"
                    )
                self.ctx.toast(message, "warning", 6500)
            else:
                self.banner_verify.hide()
                self._verified_pending = ""
            return
        self.banner_verify.hide()
        self._last_challenge = None
        self._verified_pending = ""
        self._auto_verified.discard(self._site_id)
        self._queue.extend(result.posts)
        self._next_page = int(result.next_page or self._next_page)
        self._adapter_has_more = bool(result.has_more)
        if result.total:
            self._total = int(result.total)
        if not self._queue and not self._posts:
            self.stack.setCurrentIndex(1)
            self.count_label.setText("没有找到匹配的作品")
            self.end_label.setText("")
            return
        self._append_from_queue()

    def _append_from_queue(self) -> None:
        batch = self._queue[:BATCH_SIZE]
        del self._queue[: len(batch)]
        if batch:
            self._append(batch)
            self.stack.setCurrentIndex(2)
        self._loading = False
        loaded = len(self._posts)
        self._has_more = bool(self._queue) or self._adapter_has_more
        if self._total:
            self.count_label.setText(f"共 {self._total:,} 张 · 已加载 {loaded:,}")
        else:
            self.count_label.setText(f"已加载 {loaded:,} 张")
        if self._has_more:
            self.end_label.setText("继续下拉加载更多")
        else:
            self.end_label.setText(f"已经到底了 · 共 {loaded:,} 张")

    def _finish_waterfall(self) -> None:
        self._loading = False
        self.spinner.stop()
        self._has_more = False
        loaded = len(self._posts)
        if not loaded:
            self.stack.setCurrentIndex(1)
            self.count_label.setText("没有找到匹配的作品")
            self.end_label.setText("")
            return
        if self._total:
            self.count_label.setText(f"共 {self._total:,} 张 · 已加载 {loaded:,}")
        else:
            self.count_label.setText(f"已加载 {loaded:,} 张")
        self.end_label.setText(f"已经到底了 · 共 {loaded:,} 张")

    def _on_failed(self, token: int, message: str) -> None:
        if token != self._token:
            return
        self._loading = False
        self.spinner.stop()
        self.banner_verify.hide()
        self._show_error(message, self._next_page)

    def _show_error(self, message: str, page: int) -> None:
        message = (message or "加载失败").strip()
        if len(message) > 180:
            message = message[:177] + "…"
        self.banner_label.setText(message)
        self.banner_label.setToolTip(message)
        self.banner.show()
        if not self._posts:
            self.stack.setCurrentIndex(1)
            self.count_label.setText("加载失败")
            if self.empty.subtitle_label is not None:
                self.empty.subtitle_label.setText(message)
        else:
            self.count_label.setText(f"已加载 {len(self._posts):,} 张 · 加载更多失败")

    def _append(self, posts: list[GalleryPost]) -> None:
        adapter = self.gallery.adapter(self._site_id)
        selectable = self.multi_check.isChecked()
        cards: list[GalleryCard] = []
        for post in posts:
            card = GalleryCard(
                post,
                self.gallery.thumbs,
                site_name=adapter.name,
                referer=adapter.referer,
                show_meta=False,
                show_badges=False,
                selectable=selectable,
                allow_original=False,
                tags_cn=self.gallery.tags,
            )
            card.opened.connect(self._open_viewer)
            card.action_requested.connect(self._on_card_action)
            card.geometry_changed.connect(
                lambda c=card: self._on_card_geometry(c)
            )
            card.selection_changed.connect(self._refresh_selection)
            cards.append(card)
            self._cards.append(card)
            self._posts.append(post)
        # One invalidation for the whole batch instead of one per card.
        self.masonry.addWidgets(cards)
        # Apply real column widths immediately so new cards ask for the right
        # decode edge instead of staying at the 240 px initial default.
        self.masonry.setGeometry(self.canvas.contentsRect())
        self._sync_canvas_height()
        self._refresh_selection()
        self._schedule_visible_upgrade()

    def _on_card_geometry(self, card: GalleryCard) -> None:
        """Queue a card for a column-local relayout (coalesced)."""
        self._dirty_cards.add(card)
        if not self._relayout_timer.isActive():
            self._relayout_timer.start()

    def _flush_card_relayout(self) -> None:
        if not self._dirty_cards:
            return
        cards = [card for card in self._dirty_cards if card in self._cards]
        self._dirty_cards.clear()
        if not cards:
            return
        columns = self.masonry.columns_for(cards)
        if not columns:
            self._sync_canvas_height()
            return
        height = self.masonry.relayout_columns(columns)
        self._apply_canvas_height(height)

    def _apply_canvas_height(self, height: int) -> None:
        height = max(0, int(height))
        if height == self.canvas.minimumHeight():
            return
        self.canvas.setMinimumHeight(height)
        self.canvas.updateGeometry()

    def _sync_canvas_height(self) -> None:
        if not hasattr(self, "scroll"):
            return
        width = self.scroll.viewport().width()
        if width <= 0:
            width = max(1, self.width() - 52)
        # Never let the layout's old minimum width push the 6th column past
        # the viewport in a non-fullscreen window.
        self.canvas.setMinimumWidth(0)
        self.canvas.setMaximumWidth(16777215)
        self.content.setMinimumWidth(0)
        height = self.masonry.heightForWidth(width)
        self._apply_canvas_height(height)
        self.canvas.update()

    def _on_thumb_batch(self, stats) -> None:
        if not hasattr(self, "thumb_status"):
            return
        try:
            self.thumb_status.setText(
                f"缩略图 {stats.total} 张 · {stats.elapsed:.2f}s"
            )
            self.thumb_status.setToolTip(stats.tooltip())
        except Exception:
            pass

    def _clear_cards(self) -> None:
        self._dirty_cards.clear()
        if hasattr(self, "_relayout_timer"):
            self._relayout_timer.stop()
        self.masonry.clear()
        for card in self._cards:
            card.setParent(None)
            card.deleteLater()
        self._cards.clear()
        self._posts.clear()
        if hasattr(self, "thumb_status"):
            self.thumb_status.setText("")
        self._sync_canvas_height()
        self._refresh_selection()

    def _reset_scroll(self) -> None:
        """Move the waterfall to its first row without triggering load-more."""
        if not hasattr(self, "scroll"):
            return
        try:
            bar = self.scroll.verticalScrollBar()
            bar.blockSignals(True)
            bar.setValue(bar.minimum())
            bar.blockSignals(False)
            self._last_scroll_y = 0
            if not self._immersive:
                self.top_panel.show()
            self.scroll.viewport().update()
        except Exception:
            pass
        self._schedule_visible_upgrade()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_canvas_height()
        self._position_immersive_exit()
        self._schedule_visible_upgrade()

    def _maybe_load_more(self, value: int) -> None:
        if not self._has_more or self._loading:
            return
        if not self._queue and not self._adapter_has_more:
            return
        bar = self.scroll.verticalScrollBar()
        if bar.maximum() <= 0:
            return
        if value >= bar.maximum() - 480:
            self._load_batch()

    # ------------------------------------------------------------------
    # Selection / batch download
    # ------------------------------------------------------------------
    def _toggle_batch_bar(self, checked: bool) -> None:
        checked = bool(checked)
        if self.batch_toggle.isChecked() != checked:
            self.batch_toggle.blockSignals(True)
            self.batch_toggle.setChecked(checked)
            self.batch_toggle.blockSignals(False)
        self.batch_bar.setVisible(checked)
        if not checked and self.multi_check.isChecked():
            self.multi_check.setChecked(False)
        elif checked and not self.multi_check.isChecked():
            self.multi_check.setChecked(True)
        QTimer.singleShot(0, self._sync_canvas_height)

    def _set_multi_select(self, enabled: bool) -> None:
        enabled = bool(enabled)
        for card in self._cards:
            card.set_selectable(enabled)
            if not enabled:
                card.set_selected(False)
        self._refresh_selection()

    def _refresh_selection(self) -> None:
        if not hasattr(self, "selection_label"):
            return
        selected = sum(1 for card in self._cards if card.is_selected())
        if selected:
            self.selection_label.setText(f"已选 {selected} 张")
        elif self.multi_check.isChecked():
            self.selection_label.setText("多选已开启，点击卡片勾选")
        else:
            self.selection_label.setText("未选择作品")
        self.batch_download_btn.setEnabled(selected > 0)

    def _select_all(self) -> None:
        if not self.multi_check.isChecked():
            self.multi_check.setChecked(True)
        for card in self._cards:
            card.set_selected(True)
        self._refresh_selection()

    def _clear_selection(self) -> None:
        for card in self._cards:
            card.set_selected(False)
        self._refresh_selection()

    def _selected_posts(self) -> list[GalleryPost]:
        return [card.post for card in self._cards if card.is_selected()]

    def _download_selected(self, variant: str = "file") -> None:
        posts = self._selected_posts()
        if not posts:
            self.ctx.toast("请先勾选要下载的作品", "info")
            return
        label = {"thumb": "缩略图", "sample": "大图", "file": "原文件"}.get(
            variant, "原文件"
        )
        try:
            jobs, skipped = self.gallery.downloads.enqueue(
                self._site_id, posts, variant
            )
        except Exception as exc:
            self.ctx.toast(f"加入下载失败：{exc}", "error", 3500)
            return
        if jobs:
            self._batch_ids = {job.id for job in jobs}
            self._batch_total = len(jobs)
            self._batch_done = 0
            self._batch_failed = 0
            self._batch_skipped = 0
            self._update_download_status()
            suffix = f"，{skipped} 张已存在跳过" if skipped else ""
            self.ctx.toast(
                f"已加入 {len(jobs)} 张图库下载（{label}）{suffix}",
                "success",
                3200,
            )
        elif skipped:
            self.ctx.toast(
                f"{skipped} 张文件已存在，已跳过（可在设置中改为覆盖）",
                "warning",
                3500,
            )
        self._refresh_selection()

    def _open_gallery_dir(self) -> None:
        path = self.gallery.downloads.root
        try:
            path.mkdir(parents=True, exist_ok=True)
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
        except Exception as exc:
            self.ctx.toast(f"无法打开图库下载目录：{exc}", "error")

    def _connect_downloads(self) -> None:
        manager = self.gallery.downloads
        manager.notice.connect(
            lambda message, kind: self.ctx.toast(message, kind or "info", 3500)
        )
        manager.job_updated.connect(self._on_download_job)
        manager.job_finished.connect(self._on_download_finished)
        manager.stats_changed.connect(self._update_download_status)
        manager.challenge.connect(self._on_download_challenge)
        self._update_download_status()

    def _on_download_challenge(
        self, site_id: str, job_id: str, url: str = ""
    ) -> None:
        if not bool(self.ctx.settings.get("gallery_auto_verify", True)):
            self.ctx.toast(
                "图库下载遇到人机验证，请先在图库中打开验证窗口", "warning", 4000
            )
            return
        if site_id in self._download_verify_sites:
            return
        self._download_verify_sites.add(site_id)
        QTimer.singleShot(
            0, lambda: self._verify_download(site_id, job_id, url)
        )

    def _verify_download(
        self, site_id: str, job_id: str, url: str = ""
    ) -> None:
        try:
            start_url = url or f"{self.gallery.adapter(site_id).base_url}/"
            accepted = self.gallery.open_verification(
                site_id, self, start_url
            )
        except Exception as exc:
            self.ctx.toast(f"打开验证窗口失败：{exc}", "error", 4000)
            return
        if accepted:
            self.gallery.downloads.retry(job_id)
        else:
            self._download_verify_sites.discard(site_id)

    def _on_download_job(self, job) -> None:
        if job.id in self._batch_ids:
            self._update_download_status()

    def _on_download_finished(self, job) -> None:
        if job.id in self._batch_ids:
            self._batch_ids.discard(job.id)
            if job.status == "completed":
                self._batch_done += 1
            elif job.status == "skipped":
                self._batch_skipped += 1
            else:
                self._batch_failed += 1
            if not self._batch_ids:
                self.ctx.toast(
                    f"图库下载完成：成功 {self._batch_done}，失败 {self._batch_failed}，"
                    f"跳过 {self._batch_skipped}",
                    "success" if self._batch_failed == 0 else "warning",
                    4000,
                )
        self._update_download_status()

    def _update_download_status(self) -> None:
        if not hasattr(self, "download_status"):
            return
        if self._batch_total:
            finished = self._batch_done + self._batch_failed + self._batch_skipped
            active_bytes = sum(
                job.bytes_done
                for job in self.gallery.downloads.jobs.values()
                if job.id in self._batch_ids
            )
            self.download_status.setText(
                f"本批 {finished}/{self._batch_total} · 完成 {self._batch_done}"
                f" · 失败 {self._batch_failed} · 跳过 {self._batch_skipped}"
                f" · {format_size(active_bytes)}"
            )
            return
        stats = self.gallery.downloads.stats()
        if stats["active"] or stats["completed"] or stats["failed"]:
            self.download_status.setText(
                f"图库下载：进行中 {stats['active']} · 完成 {stats['completed']}"
                f" · 失败 {stats['failed']}"
            )
        else:
            self.download_status.setText("")

    # ------------------------------------------------------------------
    # Tags / rules
    # ------------------------------------------------------------------
    def _on_tags_ready(self) -> None:
        store = self.gallery.tags
        for card in self._cards:
            card.refresh_translation()
        if store.count:
            self.site_bar.setToolTip(f"中文标签词库：{store.count:,} 条")
        elif store.error:
            self.site_bar.setToolTip(store.error)

    def _reload_rules(self) -> None:
        previous = self._site_id
        try:
            loaded, errors = self.gallery.registry.reload()
        except Exception as exc:
            self.ctx.toast(f"重载规则失败：{exc}", "error", 3500)
            return
        self._rebuild_site_list(previous)
        self._update_capabilities()
        self._reload()
        self._install_rules_watcher()
        if errors:
            self.ctx.toast(
                f"已加载 {loaded} 个站点，{len(errors)} 条规则失败：{errors[0]}",
                "warning",
                4500,
            )
        else:
            self.ctx.toast(f"已重载站点规则，共 {loaded} 个站点", "success")

    # -- rules folder watcher -------------------------------------------
    def _install_rules_watcher(self) -> None:
        try:
            existing = self._rules_watcher.files() + self._rules_watcher.directories()
            if existing:
                self._rules_watcher.removePaths(existing)
        except Exception:
            pass
        try:
            GALLERY_RULES_DIR.mkdir(parents=True, exist_ok=True)
            self._rules_watcher.addPath(str(GALLERY_RULES_DIR))
            paths = [
                str(path)
                for suffix in ("*.json", "*.py")
                for path in GALLERY_RULES_DIR.glob(suffix)
            ]
            if paths:
                self._rules_watcher.addPaths(paths)
        except Exception:
            pass

    def _schedule_rules_reload(self, _path: str = "") -> None:
        self._rules_timer.start()

    def _on_rules_changed(self) -> None:
        try:
            self.gallery.registry.reload()
        except Exception:
            return
        self._install_rules_watcher()
        self._rebuild_site_list(self._site_id)
        self._update_capabilities()
        if self._initialized:
            self._reload()

    def reload_sites(self, keep: str | None = None, reload_content: bool = False) -> None:
        self._rebuild_site_list(keep or self._site_id)
        self._update_capabilities()
        if reload_content and self._initialized:
            self._reload()

    def select_site(self, site_id: str) -> None:
        """Select an imported rule immediately after registry reload."""
        site_id = str(site_id or "")
        if not site_id or site_id not in [item.id for item in self.gallery.sites()]:
            return
        if site_id == self._site_id:
            if self._initialized:
                self._reload()
            return
        self.site_bar.set_selected(site_id, emit=True)

    def _rebuild_site_list(self, keep: str) -> None:
        adapters = self.gallery.sites()
        items = [(adapter.id, adapter.name) for adapter in adapters]
        self.site_bar.set_items(items)
        preferred = str(keep or "")
        if preferred in self.site_bar._buttons:
            target = preferred
        else:
            target = items[0][0] if items else ""
        self.site_bar.set_selected(target)
        self._site_id = self.site_bar.current
        if self._initialized:
            self.ctx.settings.set("gallery_site", self._site_id)

    # ------------------------------------------------------------------
    # Viewer / context actions
    # ------------------------------------------------------------------
    def _open_viewer(self, post: GalleryPost) -> None:
        index = next(
            (i for i, item in enumerate(self._posts) if item.key == post.key), 0
        )
        adapter = self.gallery.adapter(self._site_id)
        dialog = GalleryViewerDialog(
            self.ctx, adapter.name, self._posts, index, self
        )
        dialog.tag_search_requested.connect(self._search_tag)
        # Keep one Python reference so queued image/upscale callbacks never
        # touch a deleted C++ object after the dialog closes.
        previous = self._viewer
        self._viewer = dialog
        if previous is not None:
            try:
                previous.deleteLater()
            except RuntimeError:
                pass
        dialog.exec()

    def _search_tag(self, tag: str) -> None:
        tag = (tag or "").strip()
        if not tag:
            return
        self._query = tag
        self.ctx.settings.set("gallery_query", tag)
        self._mode = "search"
        win = self.window()
        edit = getattr(win, "search_edit", None)
        if edit is not None:
            edit.setText(tag)
        self._reload()

    def _on_card_action(self, post: GalleryPost, action: str) -> None:
        if action == "open":
            url = post.page_url or self.gallery.adapter(post.site).base_url
            QDesktopServices.openUrl(QUrl(url))
        elif action == "copy":
            QGuiApplication.clipboard().setText(post.file_url or post.page_url)
            self.ctx.toast("已复制原图链接", "success")
        elif action.startswith("download:"):
            variant = action.split(":", 1)[1]
            label = {"thumb": "缩略图", "sample": "大图", "file": "原文件"}.get(
                variant, "原文件"
            )
            try:
                jobs, skipped = self.gallery.downloads.enqueue(
                    post.site, [post], variant
                )
            except Exception as exc:
                self.ctx.toast(f"加入下载失败：{exc}", "error", 3500)
                return
            if jobs:
                self.ctx.toast(
                    f"已加入{label}下载：{jobs[0].target.name}",
                    "success",
                    3000,
                )
            elif skipped:
                self.ctx.toast(f"{label}文件已存在，已跳过", "info", 3000)
        elif action == "tag" and post.tags:
            self._search_tag(post.tags[0])

    # ------------------------------------------------------------------
    # Integration with the main window
    # ------------------------------------------------------------------
    def focus_search(self) -> None:
        if self._immersive:
            self.set_immersive(False)
        win = self.window()
        edit = getattr(win, "search_edit", None)
        if edit is not None:
            edit.setFocus(Qt.ShortcutFocusReason)
            edit.selectAll()

    def handle_escape(self) -> bool:
        if self._immersive:
            self.set_immersive(False)
            return True
        win = self.window()
        edit = getattr(win, "search_edit", None)
        if edit is not None and edit.hasFocus():
            edit.clearFocus()
            return True
        return False

    def open_url(self, url: str) -> None:
        if url:
            QDesktopServices.openUrl(QUrl(url))
