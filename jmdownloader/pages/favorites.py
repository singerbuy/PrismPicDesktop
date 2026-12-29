"""Favourites page shown after clicking the profile card."""
from __future__ import annotations

import time

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..context import AppContext
from ..models import FavoritesPage as FavoritesData
from ..models import UserProfile
from ..theme import ACCENT, PURPLE, icon
from ..widgets.base import Avatar, SegmentedControl, Spinner, label, text_button
from ..widgets.cards import AlbumCard
from ..widgets.dialogs import ConfirmDialog
from ..widgets.feedback import PageHeader
from ..widgets.layout import FlowLayout
from ..workers import run_async


class FavoritesPage(QWidget):
    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.folder_id = "0"
        self._page = 1
        self._page_count = 1
        self._total = 0
        self._loading = False
        self._loaded_once = False
        self._sync_dirty = False
        self._token = 0
        self._tab = "account"
        self._cards: list[AlbumCard] = []
        self._local_cards: list[AlbumCard] = []
        self._folder_buttons: dict[str, QWidget] = {}
        self._build()
        self.on_logout()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(30, 24, 30, 22)
        outer.setSpacing(14)
        self.header = PageHeader(
            "我的收藏夹",
            "登录 JM 后同步收藏夹，支持多选下载整本作品",
        )
        self.refresh_btn = text_button("刷新", "refresh", cls="soft")
        self.refresh_btn.clicked.connect(self.reload)
        self.refresh_btn.hide()
        self.header.add_widget(self.refresh_btn)
        self.sync_btn = text_button("同步本机收藏", "refresh", cls="soft")
        self.sync_btn.setToolTip("合并账号收藏与本机收藏，并把仅本机的收藏上传到账号")
        self.sync_btn.clicked.connect(self._sync_favorites)
        self.sync_btn.hide()
        self.header.add_widget(self.sync_btn)
        outer.addWidget(self.header)

        self.tabs = SegmentedControl(
            [("账号收藏", "account"), ("本机收藏", "local")]
        )
        self.tabs.changed.connect(self._switch_tab)
        outer.addWidget(self.tabs)

        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_login_state())
        self.stack.addWidget(self._build_main())
        self.local_page = self._build_local_page()
        self.main_stack = QStackedWidget()
        self.main_stack.addWidget(self.stack)
        self.main_stack.addWidget(self.local_page)
        outer.addWidget(self.main_stack, 1)

    def _build_login_state(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 20, 0, 0)
        layout.setSpacing(16)

        banner = QFrame()
        banner.setObjectName("LoginBanner")
        banner.setMinimumHeight(210)
        bl = QHBoxLayout(banner)
        bl.setContentsMargins(34, 28, 34, 28)
        bl.setSpacing(24)
        text = QVBoxLayout()
        text.setSpacing(9)
        eyebrow = label("JM ACCOUNT", "eyebrow")
        title = label("登录后查看你的收藏夹", "h1")
        desc = label(
            "收藏夹内容会与 JM 账号实时同步。登录后可浏览全部收藏夹、按收藏时间排序，并支持勾选多部作品批量下载。",
            "muted",
            wrap=True,
        )
        desc.setMaximumWidth(680)
        text.addWidget(eyebrow)
        text.addWidget(title)
        text.addWidget(desc)
        text.addSpacing(8)
        row = QHBoxLayout()
        login_btn = text_button("登录 JM 账号", "login", cls="primary")
        login_btn.setMinimumHeight(42)
        login_btn.clicked.connect(self.ctx.login)
        row.addWidget(login_btn)
        tip = label("仅保存 Cookie，不保存密码", "dim")
        row.addWidget(tip)
        row.addStretch(1)
        text.addLayout(row)
        bl.addLayout(text, 1)

        art = QWidget()
        art.setFixedSize(180, 140)
        art_layout = QVBoxLayout(art)
        art_layout.setAlignment(Qt.AlignCenter)
        heart = label()
        heart.setFixedSize(88, 88)
        heart.setPixmap(icon("heart", "#F0A060", 40).pixmap(40, 40))
        heart.setAlignment(Qt.AlignCenter)
        heart.setStyleSheet(
            "background: rgba(232, 132, 60, 23); border: 1px solid rgba(232, 132, 60, 46);"
            "border-radius: 26px;"
        )
        art_layout.addWidget(heart, 0, Qt.AlignHCenter)
        bl.addWidget(art)
        layout.addWidget(banner)

        info = QFrame()
        info.setProperty("card", "true")
        il = QHBoxLayout(info)
        il.setContentsMargins(22, 18, 22, 18)
        il.setSpacing(18)
        for icon_name, heading, body in (
            ("heart", "收藏夹同步", "登录后展示全部收藏夹与作品"),
            ("download", "批量下载", "勾选多部作品，一键加入队列"),
            ("shield", "隐私安全", "本地保存会话，可随时退出"),
        ):
            item = QHBoxLayout()
            item.setSpacing(10)
            ic = label()
            ic.setFixedSize(34, 34)
            ic.setPixmap(icon(icon_name, "#F0A060", 17).pixmap(17, 17))
            ic.setAlignment(Qt.AlignCenter)
            ic.setStyleSheet(
                "background: rgba(232, 132, 60, 20); border: 1px solid rgba(232, 132, 60, 33); border-radius: 10px;"
            )
            item.addWidget(ic)
            col = QVBoxLayout()
            col.setSpacing(1)
            col.addWidget(label(heading, "h3"))
            col.addWidget(label(body, "dim"))
            item.addLayout(col)
            il.addLayout(item, 1)
        layout.addWidget(info)

        steps = QFrame()
        steps.setProperty("card", "true")
        sl = QVBoxLayout(steps)
        sl.setContentsMargins(22, 18, 22, 18)
        sl.setSpacing(14)
        sl.addWidget(label("从收藏夹到本地，只需三步", "h3"))
        step_row = QHBoxLayout()
        step_row.setSpacing(18)
        for number, heading, body in (
            ("01", "登录 JM", "输入账号密码，建立安全会话"),
            ("02", "打开收藏夹", "按收藏夹筛选，查看全部作品"),
            ("03", "批量下载", "勾选作品，一键加入下载队列"),
        ):
            step = QHBoxLayout()
            step.setSpacing(10)
            num = label(number, "dim")
            num.setFixedSize(42, 42)
            num.setAlignment(Qt.AlignCenter)
            num.setStyleSheet(
                "background: rgba(232, 132, 60, 26); border: 1px solid rgba(232, 132, 60, 46);"
                "border-radius: 12px; color: #CC7435; font-size: 13px; font-weight: 700;"
            )
            step.addWidget(num)
            col = QVBoxLayout()
            col.setSpacing(1)
            col.addWidget(label(heading, "h3"))
            col.addWidget(label(body, "dim"))
            step.addLayout(col)
            step_row.addLayout(step, 1)
        sl.addLayout(step_row)
        layout.addWidget(steps)
        layout.addStretch(1)
        return page

    def _build_main(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        self.user_card = QFrame()
        self.user_card.setObjectName("LoginBanner")
        ul = QHBoxLayout(self.user_card)
        ul.setContentsMargins(22, 16, 20, 16)
        ul.setSpacing(14)
        self.avatar = Avatar("J", 52)
        ul.addWidget(self.avatar)
        user_text = QVBoxLayout()
        user_text.setSpacing(2)
        self.user_name = label("JM 用户", "h2")
        self.user_meta = label("", "muted")
        user_text.addWidget(self.user_name)
        user_text.addWidget(self.user_meta)
        ul.addLayout(user_text)
        ul.addSpacing(20)
        self.fav_count = self._user_stat("0", "收藏作品")
        self.level_stat = self._user_stat("—", "称号")
        ul.addWidget(self.fav_count)
        ul.addWidget(self.level_stat)
        self.checkin_btn = text_button("每日签到", "check", cls="soft")
        self.checkin_btn.clicked.connect(self._checkin)
        ul.addWidget(self.checkin_btn)
        ul.addStretch(1)
        logout_btn = text_button("退出登录", "logout", cls="ghost")
        logout_btn.clicked.connect(self._logout)
        ul.addWidget(logout_btn)
        layout.addWidget(self.user_card)

        folder_wrap = QFrame()
        folder_wrap.setProperty("card", "soft")
        fwl = QVBoxLayout(folder_wrap)
        fwl.setContentsMargins(14, 10, 14, 10)
        fwl.setSpacing(8)
        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(label("收藏夹", "h3"))
        self.total_label = label("", "muted")
        top.addWidget(self.total_label)
        top.addStretch(1)
        top.addWidget(label("排序", "dim"))
        self.order_combo = QComboBox()
        self.order_combo.addItem("最近收藏", "mr")
        self.order_combo.addItem("最近更新", "mp")
        self.order_combo.setFixedWidth(116)
        self.order_combo.currentIndexChanged.connect(lambda _i: self.reload())
        top.addWidget(self.order_combo)
        fwl.addLayout(top)
        self.folder_container = QWidget()
        self.folder_flow = FlowLayout(self.folder_container, margin=0, h_spacing=8, v_spacing=8)
        fwl.addWidget(self.folder_container)
        layout.addWidget(folder_wrap)

        self.batch_bar = QFrame()
        self.batch_bar.setProperty("card", "soft")
        bl = QHBoxLayout(self.batch_bar)
        bl.setContentsMargins(14, 8, 12, 8)
        bl.setSpacing(10)
        self.selection_label = label("勾选作品可批量下载整本", "muted")
        bl.addWidget(self.selection_label)
        bl.addStretch(1)
        self.select_all_btn = text_button("全选已加载", None, cls="ghost")
        self.select_all_btn.clicked.connect(self._select_all)
        clear = text_button("清空选择", None, cls="ghost")
        clear.clicked.connect(self._clear_selection)
        self.batch_download = text_button("下载所选作品", "download", cls="primary")
        self.batch_download.setEnabled(False)
        self.batch_download.clicked.connect(self._download_selected)
        bl.addWidget(self.select_all_btn)
        bl.addWidget(clear)
        bl.addWidget(self.batch_download)
        layout.addWidget(self.batch_bar)

        self.stack_inner = QStackedWidget()
        self.loading_page = QWidget()
        ll = QVBoxLayout(self.loading_page)
        ll.setAlignment(Qt.AlignCenter)
        ll.setSpacing(12)
        self.spinner = Spinner(30)
        self.loading_label = label("正在同步收藏夹…", "muted")
        ll.addWidget(self.spinner, 0, Qt.AlignHCenter)
        ll.addWidget(self.loading_label, 0, Qt.AlignHCenter)
        self.stack_inner.addWidget(self.loading_page)

        self.result_scroll = QScrollArea()
        self.result_scroll.setWidgetResizable(True)
        self.result_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.result_container = QWidget()
        self.result_layout = QVBoxLayout(self.result_container)
        self.result_layout.setContentsMargins(0, 0, 0, 0)
        self.result_layout.setSpacing(14)
        self.flow_container = QWidget()
        self.flow = FlowLayout(self.flow_container, margin=0, h_spacing=16, v_spacing=16)
        self.result_layout.addWidget(self.flow_container)
        empty = QWidget()
        empty_layout = QVBoxLayout(empty)
        empty_layout.setContentsMargins(20, 50, 20, 50)
        empty_layout.setAlignment(Qt.AlignCenter)
        empty_layout.setSpacing(8)
        empty_icon = label()
        empty_icon.setFixedSize(70, 70)
        empty_icon.setPixmap(icon("heart", "#E8843C", 30).pixmap(30, 30))
        empty_icon.setAlignment(Qt.AlignCenter)
        empty_icon.setStyleSheet(
            "background: rgba(58, 38, 29, 9); border: 1px solid rgba(58, 38, 29, 15); border-radius: 21px;"
        )
        empty_layout.addWidget(empty_icon, 0, Qt.AlignHCenter)
        empty_layout.addWidget(label("这个收藏夹还是空的", "h3"), 0, Qt.AlignHCenter)
        empty_layout.addWidget(label("去首页发现喜欢的作品吧", "muted"), 0, Qt.AlignHCenter)
        self.empty_widget = empty
        self.result_layout.addWidget(empty)
        self.empty_widget.hide()
        more_row = QWidget()
        ml = QHBoxLayout(more_row)
        ml.setContentsMargins(0, 6, 0, 12)
        ml.addStretch(1)
        self.more_btn = text_button("加载更多", "chevron_down", cls="soft")
        self.more_btn.clicked.connect(self.load_more)
        ml.addWidget(self.more_btn)
        ml.addStretch(1)
        self.more_row = more_row
        self.result_layout.addWidget(more_row)
        self.result_layout.addStretch(1)
        self.result_scroll.setWidget(self.result_container)
        self.stack_inner.addWidget(self.result_scroll)
        layout.addWidget(self.stack_inner, 1)
        return page

    def _build_local_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        bar = QFrame()
        bar.setProperty("card", "soft")
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(14, 9, 12, 9)
        bl.setSpacing(9)
        self.local_count_label = label("", "muted")
        bl.addWidget(self.local_count_label)
        bl.addStretch(1)
        self.local_sync_btn = text_button("同步到账号", "refresh", cls="soft")
        self.local_sync_btn.setToolTip("合并账号收藏，并把仅本机的收藏上传到账号收藏夹")
        self.local_sync_btn.clicked.connect(self._sync_favorites)
        bl.addWidget(self.local_sync_btn)
        self.local_remove_btn = text_button("移出本机", "trash", cls="ghost")
        self.local_remove_btn.setEnabled(False)
        self.local_remove_btn.clicked.connect(self._remove_selected_local)
        bl.addWidget(self.local_remove_btn)
        self.local_download_btn = text_button("下载所选", "download", cls="primary")
        self.local_download_btn.setEnabled(False)
        self.local_download_btn.clicked.connect(self._download_selected_local)
        bl.addWidget(self.local_download_btn)
        layout.addWidget(bar)

        self.local_scroll = QScrollArea()
        self.local_scroll.setWidgetResizable(True)
        self.local_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.local_container = QWidget()
        self.local_flow = FlowLayout(
            self.local_container, margin=0, h_spacing=16, v_spacing=16
        )
        self.local_scroll.setWidget(self.local_container)
        layout.addWidget(self.local_scroll, 1)

        self.local_empty = label(
            "还没有本机收藏。打开作品详情点击“收藏”，即可保存到本机并与账号收藏同步。",
            "muted",
            wrap=True,
        )
        self.local_empty.setAlignment(Qt.AlignCenter)
        self.local_empty.hide()
        layout.addWidget(self.local_empty, 1)
        return page

    def _user_stat(self, value: str, caption: str) -> QWidget:
        box = QWidget()
        layout = QVBoxLayout(box)
        layout.setContentsMargins(10, 0, 10, 0)
        layout.setSpacing(0)
        value_label = label(value, "stat")
        value_label.setStyleSheet("font-size: 18px; font-weight: 700;")
        layout.addWidget(value_label)
        layout.addWidget(label(caption, "dim"))
        box._value = value_label
        return box

    # ------------------------------------------------------------------
    def on_show(self) -> None:
        if self._tab == "local":
            self._update_tab_header()
            self._refresh_local()
            return
        if not self.ctx.service.is_logged_in:
            self.on_logout()
            return
        self._update_user()
        if (self._sync_dirty or not self._loaded_once) and not self._loading:
            self._sync_dirty = False
            self.reload()

    def on_login_changed(self, profile: UserProfile | None) -> None:
        if profile:
            self._loaded_once = False
            if self._tab == "account":
                self._update_user()
                if self.isVisible():
                    self.reload()
            else:
                self._refresh_local()
        else:
            self.on_logout()
            if self._tab == "local":
                self._refresh_local()

    def on_logout(self) -> None:
        self.stack.setCurrentIndex(0)
        self.refresh_btn.hide()
        self.sync_btn.hide()
        if self._tab == "account":
            self.header.title.setText("我的收藏夹")
            self.header.subtitle.setText("登录 JM 后同步收藏夹，支持多选下载整本作品")
        self._cards.clear()
        self._loaded_once = False
        self._sync_dirty = False

    def _logout(self) -> None:
        self.ctx.logout()

    def _update_user(self) -> None:
        profile = self.ctx.service.profile
        self.stack.setCurrentIndex(1)
        self.refresh_btn.show()
        self.sync_btn.show()
        self.header.title.setText("我的收藏夹")
        self.header.subtitle.setText("收藏夹内容与 JM 账号实时同步")
        if profile:
            self.avatar.set_text(profile.initial)
            self.user_name.setText(profile.display_name)
            parts = []
            if profile.uid:
                parts.append(f"UID {profile.uid}")
            if profile.level_name:
                parts.append(profile.level_name)
            parts.append("JM 账号已登录")
            self.user_meta.setText("    ·    ".join(parts))
            self.fav_count._value.setText(f"{profile.album_favorites:,}")
            self.level_stat._value.setText(profile.level_name or "—")
        else:
            self.user_name.setText("JM 用户")
            self.user_meta.setText("账号已登录")
        self.refresh_checkin_status()

    def refresh_checkin_status(self) -> None:
        try:
            last = str(self.ctx.settings.get("jm_last_checkin_date", "") or "")
            today = time.strftime("%Y-%m-%d")
            self.checkin_btn.setText("今日已签到" if last == today else "每日签到")
        except Exception:
            pass

    def _switch_tab(self, key: str) -> None:
        self._tab = key if key in ("account", "local") else "account"
        if self._tab == "local":
            self.main_stack.setCurrentWidget(self.local_page)
            self._update_tab_header()
            self._refresh_local()
            return
        self.main_stack.setCurrentWidget(self.stack)
        if not self.ctx.service.is_logged_in:
            self.on_logout()
            return
        self._update_user()
        if (self._sync_dirty or not self._loaded_once) and not self._loading:
            self._sync_dirty = False
            self.reload()

    def _update_tab_header(self) -> None:
        if self._tab == "local":
            self.header.title.setText("本机收藏")
            self.header.subtitle.setText(
                "保存在本机的收藏，登录后可与 JM 账号收藏双向同步"
            )
            self.refresh_btn.hide()
            self.sync_btn.hide()
            return
        if self.ctx.service.is_logged_in:
            self.header.title.setText("我的收藏夹")
            self.header.subtitle.setText("收藏夹内容与 JM 账号实时同步")
        else:
            self.header.title.setText("我的收藏夹")
            self.header.subtitle.setText(
                "登录 JM 后同步收藏夹，支持多选下载整本作品"
            )

    def _sync_favorites(self) -> None:
        if not self.ctx.service.is_logged_in:
            self.ctx.toast("请先登录 JM 账号后再同步收藏", "warning")
            self.ctx.login(False)
            if self.ctx.service.is_logged_in:
                self.ctx.window.sync_favorites(manual=True)
            return
        self.ctx.window.sync_favorites(manual=True)

    def _checkin(self) -> None:
        self.ctx.window.run_checkin(manual=True)

    # -- local favourites -------------------------------------------------
    def _clear_local_cards(self) -> None:
        for card in self._local_cards:
            card.setParent(None)
            card.deleteLater()
        self._local_cards.clear()

    def _refresh_local(self) -> None:
        store = getattr(self.ctx, "local_favorites", None)
        entries = store.list() if store is not None else []
        self._clear_local_cards()
        for entry in entries:
            card = AlbumCard(
                entry.to_summary(), self.local_container, selectable=True
            )
            card.opened.connect(
                lambda aid: self.ctx.open_detail(aid, from_page="favorites")
            )
            card.selection_changed.connect(self._refresh_local_selection)
            self.local_flow.addWidget(card)
            self._local_cards.append(card)
        self.local_container.adjustSize()
        self.local_flow.invalidate()
        self.local_container.update()
        local_only = sum(1 for entry in entries if entry.is_local_only)
        self._local_base_text = f"共 {len(entries)} 部作品" + (
            f" · 仅本机 {local_only} 部" if local_only else ""
        )
        self.local_count_label.setText(self._local_base_text)
        self.local_empty.setVisible(not entries)
        self.local_scroll.setVisible(bool(entries))
        self._refresh_local_selection()

    def _refresh_local_selection(self) -> None:
        selected = [card for card in self._local_cards if card.is_selected()]
        self.local_remove_btn.setEnabled(bool(selected))
        self.local_download_btn.setEnabled(bool(selected))
        base = getattr(self, "_local_base_text", "本机收藏")
        if selected:
            self.local_count_label.setText(f"{base} · 已选 {len(selected)} 部")
        else:
            self.local_count_label.setText(base)

    def _download_selected_local(self) -> None:
        selected = [card for card in self._local_cards if card.is_selected()]
        if not selected:
            return
        if len(selected) > 1 and self.ctx.settings.get("confirm_batch", True):
            if not ConfirmDialog.ask(
                self.ctx.window,
                "批量下载本机收藏",
                f"将下载 {len(selected)} 部作品的全部章节，确定加入下载队列吗？",
                "开始下载",
            ):
                return
        self.ctx.download_albums([card.album.id for card in selected])

    def _remove_selected_local(self) -> None:
        selected = [card for card in self._local_cards if card.is_selected()]
        if not selected:
            return
        if not ConfirmDialog.ask(
            self.ctx.window,
            "移出本机收藏",
            f"确定将选中的 {len(selected)} 部作品移出本机收藏吗？"
            "账号收藏夹中的内容不会被删除。",
            "移出",
            danger=True,
        ):
            return
        store = getattr(self.ctx, "local_favorites", None)
        if store is None:
            return
        removed = 0
        for card in selected:
            if store.remove(card.album.id):
                removed += 1
        self._refresh_local()
        self.ctx.toast(f"已移出 {removed} 部本机收藏", "info")

    def mark_sync_dirty(self) -> None:
        """Flag the account favourites as stale so the next visit refreshes."""
        if self.ctx.service.is_logged_in:
            self._sync_dirty = True

    def refresh_after_sync(self) -> None:
        # Mark the account list stale even when another tab/page is active, so
        # returning to the account favourites reloads the synced content.
        self.mark_sync_dirty()
        self._update_tab_header()
        if self._tab == "local":
            self._refresh_local()
        elif self.ctx.service.is_logged_in and self.isVisible() and not self._loading:
            self._sync_dirty = False
            self._update_user()
            self.reload()

    # ------------------------------------------------------------------
    def reload(self) -> None:
        if not self.ctx.service.is_logged_in:
            self.on_logout()
            return
        self._token += 1
        self._loading = False
        self._page = 1
        self._page_count = 1
        self._clear_cards()
        self._clear_selection()
        self.total_label.setText("正在同步…")
        self.stack_inner.setCurrentIndex(0)
        self.spinner.start()
        self._fetch()

    def load_more(self) -> None:
        if self._loading or self._page >= self._page_count:
            return
        self._page += 1
        self.more_btn.setEnabled(False)
        self._fetch()

    def _fetch(self) -> None:
        if self._loading:
            return
        self._loading = True
        self._token += 1
        token = self._token
        page = self._page
        folder_id = self.folder_id
        order_by = self.order_combo.currentData() or "mr"

        def done(result: FavoritesData) -> None:
            if token != self._token:
                return
            self._loading = False
            self.spinner.stop()
            self.more_btn.setEnabled(True)
            self._loaded_once = True
            self._sync_dirty = False
            store = getattr(self.ctx, "local_favorites", None)
            if store is not None:
                try:
                    store.merge_account_page(result.albums)
                except Exception:
                    pass
            self._total = result.total
            self._page_count = max(1, result.page_count)
            self.total_label.setText(f"共 {result.total:,} 部作品")
            self._build_folders(result)
            self._append(result.albums)
            self.stack_inner.setCurrentIndex(1)
            self.empty_widget.setVisible(not self._cards)
            self.more_row.setVisible(bool(self._cards) and page < self._page_count)

        def fail(message: str) -> None:
            if token != self._token:
                return
            self._loading = False
            self.spinner.stop()
            self.more_btn.setEnabled(True)
            expired = any(key in message for key in ("登录", "用户", "user_missing", "401", "cookies"))
            if expired and self.ctx.service.is_logged_in:
                self.ctx.service.clear_session()
                self.ctx.window.on_logout()
                self.ctx.toast("登录状态已过期，请重新登录 JM", "warning", 3600)
                return
            self.total_label.setText("同步失败")
            self.ctx.toast(message, "error", 3500)
            if not self._cards:
                self.stack_inner.setCurrentIndex(1)
                self.empty_widget.show()

        run_async(
            self.ctx.service.favorites,
            folder_id,
            page,
            order_by,
            on_result=done,
            on_error=fail,
        )

    def _build_folders(self, page: FavoritesData) -> None:
        # Rebuild only when the set of folders changed.
        current_ids = set(self._folder_buttons)
        new_ids = {"0"} | {folder.id for folder in page.folders}
        if current_ids == new_ids:
            return
        while self.folder_flow.count():
            item = self.folder_flow.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._folder_buttons.clear()
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        entries = [("0", "全部收藏")]
        seen = {"0"}
        for folder in page.folders:
            if folder.id not in seen and folder.id != "":
                entries.append((folder.id, folder.name))
                seen.add(folder.id)
        for index, (fid, name) in enumerate(entries):
            btn = text_button(name, None, cls="chip")
            btn.setCheckable(True)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setChecked(fid == self.folder_id)
            btn.clicked.connect(lambda _c=False, value=fid: self._switch_folder(value))
            self._group.addButton(btn, index)
            self.folder_flow.addWidget(btn)
            self._folder_buttons[fid] = btn
        self.folder_container.updateGeometry()

    def _switch_folder(self, folder_id: str) -> None:
        if folder_id == self.folder_id:
            return
        self.folder_id = folder_id
        self.reload()

    def _append(self, albums) -> None:
        for album in albums:
            card = AlbumCard(album, self.flow_container, selectable=True)
            card.opened.connect(lambda aid: self.ctx.open_detail(aid, from_page="favorites"))
            card.selection_changed.connect(self._refresh_selection)
            self.flow.addWidget(card)
            self._cards.append(card)
        self.flow_container.adjustSize()
        self.flow.invalidate()
        self.flow_container.update()
        self._refresh_selection()

    def _refresh_selection(self) -> None:
        selected = [card for card in self._cards if card.is_selected()]
        self.selection_label.setText(
            f"已选择 {len(selected)} 部作品，将下载全部章节"
            if selected
            else "勾选作品可批量下载整本"
        )
        self.batch_download.setEnabled(bool(selected))

    def _select_all(self) -> None:
        for card in self._cards:
            card.set_selected(True)
        self._refresh_selection()

    def _clear_selection(self) -> None:
        for card in self._cards:
            card.set_selected(False)
        self._refresh_selection()

    def _download_selected(self) -> None:
        selected = [card for card in self._cards if card.is_selected()]
        if not selected:
            return
        if len(selected) > 1 and self.ctx.settings.get("confirm_batch", True):
            if not ConfirmDialog.ask(
                self.ctx.window,
                "批量下载收藏",
                f"将下载 {len(selected)} 部作品的全部章节，确定加入下载队列吗？",
                "开始下载",
            ):
                return
        self.ctx.download_albums([card.album.id for card in selected])
        self._clear_selection()

    def _clear_cards(self) -> None:
        for card in self._cards:
            card.setParent(None)
            card.deleteLater()
        self._cards.clear()
