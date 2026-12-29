"""Album detail page: metadata, chapter table and downloads."""
from __future__ import annotations

import shiboken6
from PySide6.QtCore import QEvent, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPolygonF, QPainter, QPen, QGuiApplication
from PySide6.QtCore import QPointF
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..context import AppContext
from ..models import AlbumDetail, ChapterInfo
from ..theme import ACCENT, GOLD, PURPLE, icon
from ..widgets.base import CoverLabel, Spinner, TagButton, label, text_button
from ..widgets.comments import CommentsPanel
from ..widgets.dialogs import ConfirmDialog
from ..widgets.layout import FlowLayout
from ..workers import run_async
from .reader import ReaderPane


class CheckBoxDelegate(QStyledItemDelegate):
    """Draws a crisp rounded checkbox in the first table column."""

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        if option.state & QStyle.State_Selected:
            painter.fillRect(option.rect, QColor(255, 79, 123, 22))
        checked = index.data(Qt.CheckStateRole) == Qt.Checked
        size = 19
        rect = QRectF(
            option.rect.center().x() - size / 2,
            option.rect.center().y() - size / 2,
            size,
            size,
        )
        if checked:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(ACCENT))
            painter.drawRoundedRect(rect, 5, 5)
            pen = QPen(QColor("#FFFFFF"), 2.0)
            pen.setCapStyle(Qt.RoundCap)
            pen.setJoinStyle(Qt.RoundJoin)
            painter.setPen(pen)
            painter.drawPolyline(
                QPolygonF(
                    [
                        QPointF(rect.left() + 4.5, rect.center().y()),
                        QPointF(rect.center().x() - 1, rect.bottom() - 5),
                        QPointF(rect.right() - 4, rect.top() + 5),
                    ]
                )
            )
        else:
            painter.setPen(QPen(QColor("#C9B8AA"), 1.7))
            painter.setBrush(QColor("#FFFFFF"))
            painter.drawRoundedRect(rect, 5, 5)
        painter.restore()

    def editorEvent(self, event, model, option, index) -> bool:
        if event.type() == QEvent.MouseButtonRelease and event.button() == Qt.LeftButton:
            current = index.data(Qt.CheckStateRole)
            new_state = Qt.Unchecked if current == Qt.Checked else Qt.Checked
            model.setData(index, new_state, Qt.CheckStateRole)
            return True
        return super().editorEvent(event, model, option, index)

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        size.setHeight(44)
        return size


class DetailPage(QWidget):
    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.detail: AlbumDetail | None = None
        self._from_page = "home"
        self._token = 0
        self._loading = False
        self._updating_table = False
        self._pending_history = None
        self._favorite_busy = False
        self._detail_tags: list[str] = []
        self._build()
        from ..gallery.tags_cn import connect_tag_refresh

        connect_tag_refresh(self, self._refresh_tag_display)

    def _refresh_tag_display(self) -> None:
        if self._detail_tags:
            self._populate_tags(self._detail_tags)

    # ------------------------------------------------------------------
    def _build(self) -> None:
        self.setObjectName("DetailPage")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.view_stack = QStackedWidget()
        outer.addWidget(self.view_stack)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.content = QWidget()
        self.content_layout = QVBoxLayout(self.content)
        self.content_layout.setContentsMargins(30, 18, 30, 36)
        self.content_layout.setSpacing(16)
        self.scroll.setWidget(self.content)

        nav = QHBoxLayout()
        nav.setSpacing(10)
        self.back_btn = text_button("返回", "back", cls="ghost")
        self.back_btn.clicked.connect(self._go_back)
        nav.addWidget(self.back_btn)
        self.breadcrumb = label("作品详情", "muted")
        nav.addWidget(self.breadcrumb)
        nav.addStretch(1)
        self.copy_btn = text_button("复制编号", "copy", cls="ghost")
        self.copy_btn.clicked.connect(self._copy_id)
        nav.addWidget(self.copy_btn)
        self.content_layout.addLayout(nav)

        self.state_widget = QWidget()
        state_layout = QVBoxLayout(self.state_widget)
        state_layout.setAlignment(Qt.AlignCenter)
        state_layout.setSpacing(12)
        self.spinner = Spinner(32)
        self.state_label = label("正在获取作品信息…", "muted")
        self.retry_btn = text_button("重新加载", "refresh", cls="soft")
        self.retry_btn.clicked.connect(lambda: self.load(self._current_id, self._from_page))
        self.retry_btn.hide()
        state_layout.addWidget(self.spinner, 0, Qt.AlignHCenter)
        state_layout.addWidget(self.state_label, 0, Qt.AlignHCenter)
        state_layout.addWidget(self.retry_btn, 0, Qt.AlignHCenter)
        self.content_layout.addWidget(self.state_widget)

        self.body = QWidget()
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(0, 0, 0, 0)
        self.body_layout.setSpacing(16)
        self.content_layout.addWidget(self.body)
        self.content_layout.addStretch(1)

        self._build_hero()
        self._build_chapters()
        self.comments = CommentsPanel(self.ctx, self)
        self.body_layout.addWidget(self.comments)

        self.body.hide()
        self.view_stack.addWidget(self.scroll)
        self.reader_pane = ReaderPane(self.ctx, self)
        self.reader_pane.back_requested.connect(self._close_reader)
        self.reader_pane.position_changed.connect(self._on_reader_position)
        self.reader_pane.chapter_changed.connect(self._on_reader_chapter)
        self.view_stack.addWidget(self.reader_pane)
        self.view_stack.setCurrentWidget(self.scroll)
        self._current_id = ""

    def _build_hero(self) -> None:
        self.hero = QFrame()
        self.hero.setObjectName("DetailHero")
        self.hero.setMinimumHeight(382)
        layout = QHBoxLayout(self.hero)
        layout.setContentsMargins(28, 26, 30, 26)
        layout.setSpacing(26)

        cover_box = QWidget()
        cover_box.setFixedSize(246, 326)
        self.cover = CoverLabel(230, 310, 14, cover_box, clickable=False)
        self.cover.move(8, 8)
        shadow = QGraphicsDropShadowEffect(self.cover)
        shadow.setBlurRadius(52)
        shadow.setOffset(0, 14)
        shadow.setColor(QColor(0, 0, 0, 180))
        self.cover.setGraphicsEffect(shadow)
        layout.addWidget(cover_box, 0, Qt.AlignTop)

        info = QVBoxLayout()
        info.setContentsMargins(0, 2, 0, 0)
        info.setSpacing(9)
        top = QHBoxLayout()
        top.setSpacing(8)
        self.category_label = label("", "badge")
        self.category_label.hide()
        top.addWidget(self.category_label)
        self.id_label = label("", "dim")
        top.addWidget(self.id_label)
        top.addStretch(1)
        info.addLayout(top)

        self.title_label = label("", "heroTitle", wrap=True)
        self.title_label.setStyleSheet("font-size: 28px;")
        self.title_label.setMaximumWidth(980)
        info.addWidget(self.title_label)
        self.author_label = label("", "accent")
        info.addWidget(self.author_label)

        self.tags_container = QWidget()
        self.tags_flow = FlowLayout(self.tags_container, margin=0, h_spacing=6, v_spacing=6)
        self.tags_container.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)
        self.tags_container.setMaximumHeight(72)
        info.addWidget(self.tags_container)

        self.description_label = label("", "muted", wrap=True)
        self.description_label.setMaximumWidth(960)
        self.description_label.setMaximumHeight(64)
        info.addWidget(self.description_label)

        self.stats_row = QHBoxLayout()
        self.stats_row.setSpacing(26)
        self.stat_views = self._stat_block("—", "观看")
        self.stat_likes = self._stat_block("—", "收藏")
        self.stat_pages = self._stat_block("—", "页数")
        self.stat_chapters = self._stat_block("—", "章节")
        for block in (self.stat_views, self.stat_likes, self.stat_pages, self.stat_chapters):
            self.stats_row.addWidget(block)
        self.stats_row.addStretch(1)
        info.addLayout(self.stats_row)
        info.addStretch(1)

        actions = QHBoxLayout()
        actions.setSpacing(10)
        self.favorite_btn = text_button("收藏", "heart", cls="soft")
        self.favorite_btn.setMinimumHeight(42)
        self.favorite_btn.setToolTip("加入或移出本机收藏，不影响 JM 账号收藏")
        self.favorite_btn.clicked.connect(self._toggle_favorite)
        self.account_favorite_btn = text_button("收藏到账号", "heart", cls="soft")
        self.account_favorite_btn.setMinimumHeight(42)
        self.account_favorite_btn.setToolTip("收藏到 JM 账号收藏夹（未登录将提示登录）")
        self.account_favorite_btn.clicked.connect(self._toggle_account_favorite)
        self.read_btn = text_button("在线阅读", "book", cls="soft")
        self.read_btn.setMinimumHeight(42)
        self.read_btn.clicked.connect(lambda: self._open_reader())
        self.download_all_btn = text_button("下载全部章节", "download", cls="primary")
        self.download_all_btn.setMinimumHeight(42)
        self.download_all_btn.clicked.connect(self._download_all)
        self.download_selected_btn = text_button("下载所选章节", "download", cls="soft")
        self.download_selected_btn.setMinimumHeight(42)
        self.download_selected_btn.clicked.connect(self._download_selected)
        actions.addWidget(self.favorite_btn)
        actions.addWidget(self.account_favorite_btn)
        actions.addWidget(self.read_btn)
        actions.addWidget(self.download_all_btn)
        actions.addWidget(self.download_selected_btn)
        actions.addStretch(1)
        info.addLayout(actions)

        layout.addLayout(info, 1)
        self.body_layout.addWidget(self.hero)

    def _stat_block(self, value: str, caption: str) -> QWidget:
        box = QWidget()
        vl = QVBoxLayout(box)
        vl.setContentsMargins(0, 0, 0, 0)
        vl.setSpacing(1)
        value_label = label(value, "stat")
        value_label.setStyleSheet("font-size: 19px; font-weight: 700;")
        cap = label(caption, "dim")
        vl.addWidget(value_label)
        vl.addWidget(cap)
        box._value = value_label
        return box

    def _build_chapters(self) -> None:
        card = QFrame()
        card.setProperty("card", "true")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)

        head = QHBoxLayout()
        head.setSpacing(10)
        title = label("章节目录", "h2")
        head.addWidget(title)
        self.chapter_count = label("", "muted")
        head.addWidget(self.chapter_count)
        self.read_hint = label("双击或选中章节后阅读", "dim")
        head.addWidget(self.read_hint)
        head.addStretch(1)
        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText("筛选章节…")
        self.filter_edit.setFixedWidth(210)
        self.filter_edit.addAction(icon("search", "#8C6B5A", 15), QLineEdit.LeadingPosition)
        self.filter_edit.textChanged.connect(self._apply_filter)
        head.addWidget(self.filter_edit)
        self.select_all_btn = text_button("全选", "check", cls="ghost")
        self.select_all_btn.clicked.connect(lambda: self._set_all_checked(True))
        self.clear_btn = text_button("清除", None, cls="ghost")
        self.clear_btn.clicked.connect(lambda: self._set_all_checked(False))
        head.addWidget(self.select_all_btn)
        head.addWidget(self.clear_btn)
        layout.addLayout(head)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["", "话", "章节标题", "章节 ID"])
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setFocusPolicy(Qt.NoFocus)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.table.setFixedHeight(470)
        self.table.setItemDelegateForColumn(0, CheckBoxDelegate(self.table))
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Fixed)
        header.setSectionResizeMode(1, QHeaderView.Fixed)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        header.setSectionResizeMode(3, QHeaderView.Fixed)
        self.table.setColumnWidth(0, 50)
        self.table.setColumnWidth(1, 72)
        self.table.setColumnWidth(3, 108)
        for column in range(4):
            header_item = self.table.horizontalHeaderItem(column)
            if header_item:
                header_item.setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter if column == 2 else Qt.AlignCenter)
        self.table.verticalHeader().setDefaultSectionSize(44)
        self.table.itemChanged.connect(self._on_table_changed)
        self.table.itemSelectionChanged.connect(self._update_selection_label)
        self.table.cellDoubleClicked.connect(self._on_cell_double_clicked)
        self.table.setToolTip("双击章节开始在线阅读")
        layout.addWidget(self.table)

        foot = QHBoxLayout()
        foot.setSpacing(10)
        self.selected_label = label("未选择章节", "muted")
        foot.addWidget(self.selected_label)
        foot.addStretch(1)
        self.footer_read = text_button("阅读本章", "book", cls="soft")
        self.footer_read.setEnabled(False)
        self.footer_read.clicked.connect(self._read_current_row)
        foot.addWidget(self.footer_read)
        self.footer_download = text_button("下载所选章节", "download", cls="primary")
        self.footer_download.setEnabled(False)
        self.footer_download.clicked.connect(self._download_selected)
        foot.addWidget(self.footer_download)
        layout.addLayout(foot)

        self.body_layout.addWidget(card)

    # ------------------------------------------------------------------
    def load(self, album_id: str, from_page: str = "home") -> None:
        if hasattr(self, "reader_pane"):
            self.save_reading_position()
            self.reader_pane.stop()
            self.view_stack.setCurrentWidget(self.scroll)
        if self._pending_history is not None and self._pending_history.album_id != str(album_id):
            self._pending_history = None
        self._current_id = str(album_id)
        self._from_page = from_page or "home"
        self._token += 1
        token = self._token
        self._loading = True
        self.detail = None
        self._favorite_busy = False
        self.comments.clear()
        self.body.hide()
        self.state_widget.show()
        self.spinner.start()
        self.state_label.setText("正在获取作品信息…")
        self.retry_btn.hide()
        self.breadcrumb.setText("作品详情")
        self.back_btn.setText(self._back_text())
        self.read_btn.setEnabled(False)
        self.download_all_btn.setEnabled(False)
        self.download_selected_btn.setEnabled(False)

        def done(detail: AlbumDetail) -> None:
            if token != self._token:
                return
            self._loading = False
            self.spinner.stop()
            self.detail = detail
            self._populate(detail)
            self.state_widget.hide()
            self.body.show()
            self.scroll.verticalScrollBar().setValue(0)
            if self._pending_history is not None:
                QTimer.singleShot(180, self._open_pending_history)

        def fail(message: str) -> None:
            if token != self._token:
                return
            self._loading = False
            self.spinner.stop()
            self.state_label.setText(f"作品加载失败\n{message}")
            self.state_label.setStyleSheet("color: #D9534F;")
            self.retry_btn.show()
            self.breadcrumb.setText("作品详情 · 加载失败")

        run_async(self.ctx.service.album_detail, self._current_id, on_result=done, on_error=fail)

    def _back_text(self) -> str:
        return {
            "search": "返回搜索",
            "home": "返回首页",
            "category": "返回分类",
            "favorites": "返回收藏夹",
            "reading": "返回阅读",
        }.get(self._from_page, "返回")

    def _go_back(self) -> None:
        if hasattr(self, "reader_pane") and self.view_stack.currentWidget() is self.reader_pane:
            if self.reader_pane.is_fullscreen():
                self.reader_pane._set_fullscreen(False)
                return
            self._close_reader()
            return
        self.ctx.go_page(self._from_page if self._from_page in ("search", "home", "category", "favorites", "reading") else "home")

    def on_fullscreen_cancelled(self) -> None:
        if hasattr(self, "reader_pane"):
            self.reader_pane.on_fullscreen_cancelled()

    def _populate(self, detail: AlbumDetail) -> None:
        self.title_label.setText(detail.display_title)
        self.author_label.setText(f"作者  {detail.display_author}")
        from ..gallery.tags_cn import display_tag

        self.category_label.setText(
            " / ".join(display_tag(x) for x in (detail.tags[:1] or []) if x) or "JM 作品"
        )
        self.category_label.hide()
        self.id_label.setText(f"JM{detail.id}    ·    {detail.pub_date or '未知日期'}")
        self.cover.load(detail.id, detail.cover_url)
        self._populate_tags(detail.tags)
        self.description_label.setText(detail.description)
        self.description_label.setVisible(bool(detail.description))
        self.stat_views._value.setText(detail.views or "—")
        self.stat_likes._value.setText(detail.likes or "—")
        self.stat_pages._value.setText(f"{detail.page_count:,}" if detail.page_count else "—")
        self.stat_chapters._value.setText(f"{detail.chapter_count:,}")
        self.chapter_count.setText(f"共 {detail.chapter_count} 话")
        self._populate_table(detail.chapters)
        self.read_btn.setEnabled(bool(detail.chapters))
        self.download_all_btn.setEnabled(bool(detail.chapters))
        self._sync_local_favorite(detail)
        self._update_favorite_button()
        self.comments.set_album(detail.id, detail.comment_count)
        self.comments.refresh_login_state(reload=False)
        self.breadcrumb.setText("作品详情")

    # ------------------------------------------------------------------
    # Local favourites / account sync
    # ------------------------------------------------------------------
    def _sync_local_favorite(self, detail: AlbumDetail) -> None:
        store = getattr(self.ctx, "local_favorites", None)
        if store is None:
            return
        try:
            if detail.is_favorite:
                store.upsert_account(detail.to_summary())
                store.save()
        except Exception:
            pass

    def _update_favorite_button(self) -> None:
        if not hasattr(self, "favorite_btn"):
            return
        store = getattr(self.ctx, "local_favorites", None)
        detail = self.detail
        local = bool(store and detail and store.contains(detail.id))
        logged_in = bool(self.ctx.service.is_logged_in)
        if self._favorite_busy:
            self.favorite_btn.setText("处理中…")
            self.account_favorite_btn.setText("处理中…")
            self.favorite_btn.setEnabled(False)
            self.account_favorite_btn.setEnabled(False)
            return
        self.favorite_btn.setEnabled(detail is not None)
        self.favorite_btn.setText("已在本机" if local else "收藏")
        self.favorite_btn.setToolTip(
            "从本机收藏移除（不影响账号收藏）" if local
            else "仅加入本机收藏，不影响 JM 账号收藏"
        )
        self.account_favorite_btn.setEnabled(detail is not None)
        if not logged_in:
            self.account_favorite_btn.setText("收藏到账号")
            self.account_favorite_btn.setToolTip("点击将弹出 JM 账号登录窗口")
        elif detail is not None and detail.is_favorite:
            self.account_favorite_btn.setText("取消账号收藏")
            self.account_favorite_btn.setToolTip("从 JM 账号收藏夹移除")
        else:
            self.account_favorite_btn.setText("收藏到账号")
            self.account_favorite_btn.setToolTip("加入 JM 账号收藏夹")

    def _set_favorite_busy(self, busy: bool) -> None:
        self._favorite_busy = bool(busy)
        self._update_favorite_button()

    def _toggle_favorite(self) -> None:
        """Local-only favourite toggle, kept separate from account favourites."""
        detail = self.detail
        store = getattr(self.ctx, "local_favorites", None)
        if detail is None or store is None or self._favorite_busy:
            return
        album_id = detail.id
        summary = detail.to_summary()
        if store.contains(album_id):
            store.remove(album_id)
            self._update_favorite_button()
            self.ctx.toast("已从本机收藏移除", "info")
        else:
            store.upsert_local(summary, in_account=bool(detail.is_favorite))
            self._update_favorite_button()
            self.ctx.toast("已加入本机收藏", "success")

    def _toggle_account_favorite(self) -> None:
        """Account favourite toggle; prompt login first when signed out."""
        detail = self.detail
        if detail is None or self._favorite_busy:
            return
        if not self.ctx.service.is_logged_in:
            self.ctx.login(navigate=False)
            return
        album_id = detail.id
        summary = detail.to_summary()
        self._set_favorite_busy(True)
        if detail.is_favorite:
            run_async(
                self.ctx.service.remove_favorite_album,
                album_id,
                on_result=lambda message, s=summary: self._on_account_favorite_removed(
                    message, s
                ),
                on_error=self._on_favorite_failed,
            )
        else:
            run_async(
                self.ctx.service.add_favorite_album,
                album_id,
                on_result=lambda message, s=summary: self._on_account_favorite_added(
                    message, s
                ),
                on_error=self._on_favorite_failed,
            )

    def _mark_account_favorites_stale(self) -> None:
        favorites = getattr(self.ctx.window, "favorites_page", None)
        if favorites is not None:
            favorites.mark_sync_dirty()

    def _on_account_favorite_added(self, message, summary) -> None:
        store = getattr(self.ctx, "local_favorites", None)
        if store is not None:
            store.upsert_local(summary, in_account=True)
        if self.detail is not None and self.detail.id == summary.id:
            self.detail.is_favorite = True
        self._mark_account_favorites_stale()
        self._set_favorite_busy(False)
        self.ctx.toast(str(message or "") or "已收藏到 JM 账号", "success")

    def _on_account_favorite_removed(self, message, summary) -> None:
        store = getattr(self.ctx, "local_favorites", None)
        if store is not None:
            store.set_in_account(summary.id, False)
        if self.detail is not None and self.detail.id == summary.id:
            self.detail.is_favorite = False
        self._mark_account_favorites_stale()
        self._set_favorite_busy(False)
        self.ctx.toast(str(message or "") or "已从 JM 账号收藏移除", "info")

    def _on_favorite_failed(self, message: str) -> None:
        self._set_favorite_busy(False)
        handler = getattr(self.ctx.window, "_maybe_expire_session", None)
        if callable(handler) and handler(message):
            return
        self.ctx.toast(str(message or "收藏操作失败"), "error", 3500)

    def refresh_login_state(self) -> None:
        self.comments.refresh_login_state()
        self.refresh_favorite_state()

    def on_login_changed(self) -> None:
        self.comments.refresh_login_state()
        if self.detail is not None:
            self._sync_local_favorite(self.detail)
        self.refresh_favorite_state()

    def refresh_favorite_state(self) -> None:
        """Reconcile the heart state with the local/account favourite mirror."""
        detail = self.detail
        store = getattr(self.ctx, "local_favorites", None)
        if (
            detail is not None
            and store is not None
            and self.ctx.service.is_logged_in
        ):
            entry = store.get(detail.id)
            detail.is_favorite = bool(entry is not None and entry.in_account)
        self._update_favorite_button()

    def _populate_tags(self, tags: list[str]) -> None:
        self._detail_tags = list(tags)
        while self.tags_flow.count():
            item = self.tags_flow.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        for tag in tags[:14]:
            chip = TagButton(tag)
            chip.tag_clicked.connect(self.ctx.go_tag_search)
            self.tags_flow.addWidget(chip)
        if len(tags) > 14:
            more = label(f"+{len(tags) - 14}", "dim")
            more.setStyleSheet("padding: 3px 6px;")
            self.tags_flow.addWidget(more)
        self.tags_container.setMinimumHeight(34 if tags else 0)
        self.tags_container.updateGeometry()

    def _populate_table(self, chapters: list[ChapterInfo]) -> None:
        self._updating_table = True
        self.table.setRowCount(0)
        self.table.setRowCount(len(chapters))
        for row, chapter in enumerate(chapters):
            check = QTableWidgetItem("")
            check.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable | Qt.ItemIsSelectable)
            check.setCheckState(Qt.Unchecked)
            self.table.setItem(row, 0, check)
            index_item = QTableWidgetItem(f"{chapter.index:03d}")
            index_item.setForeground(QColor("#8C6B5A"))
            index_item.setTextAlignment(Qt.AlignCenter)
            self.table.setItem(row, 1, index_item)
            title_item = QTableWidgetItem(chapter.display_name)
            title_item.setToolTip(chapter.display_name)
            self.table.setItem(row, 2, title_item)
            id_item = QTableWidgetItem(chapter.photo_id)
            id_item.setForeground(QColor("#A28571"))
            id_item.setTextAlignment(Qt.AlignCenter)
            self.table.setItem(row, 3, id_item)
        self._updating_table = False
        self.table.setFixedHeight(min(470, max(132, len(chapters) * 44 + 42)))
        self._update_selection_label()

    def _on_table_changed(self, item: QTableWidgetItem) -> None:
        if self._updating_table or item.column() != 0:
            return
        self._update_selection_label()

    def _checked_rows(self) -> list[int]:
        rows = []
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item and item.checkState() == Qt.Checked:
                rows.append(row)
        return rows

    def _selected_chapters(self) -> list[ChapterInfo]:
        if not self.detail:
            return []
        result = []
        for row in self._checked_rows():
            if row < len(self.detail.chapters):
                result.append(self.detail.chapters[row])
        return result

    def _update_selection_label(self) -> None:
        count = len(self._selected_chapters())
        self.selected_label.setText(f"已选择 {count} 个章节" if count else "未选择章节")
        self.footer_download.setEnabled(count > 0)
        self.download_selected_btn.setEnabled(count > 0)
        self.footer_read.setEnabled(bool(self.detail) and self.table.currentRow() >= 0)

    def _set_all_checked(self, checked: bool) -> None:
        self._updating_table = True
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item:
                item.setCheckState(Qt.Checked if checked else Qt.Unchecked)
        self._updating_table = False
        self.table.setFixedHeight(min(470, max(132, len(chapters) * 44 + 42)))
        self._update_selection_label()

    def _apply_filter(self, text: str) -> None:
        query = text.strip().lower()
        for row in range(self.table.rowCount()):
            if not query:
                self.table.setRowHidden(row, False)
                continue
            name = self.table.item(row, 2).text().lower() if self.table.item(row, 2) else ""
            index = self.table.item(row, 1).text() if self.table.item(row, 1) else ""
            pid = self.table.item(row, 3).text() if self.table.item(row, 3) else ""
            self.table.setRowHidden(row, not (query in name or query in index or query in pid))
        self._update_selection_label()

    # ------------------------------------------------------------------
    def _download_selected(self) -> None:
        chapters = self._selected_chapters()
        if not chapters or not self.detail:
            self.ctx.toast("请先勾选章节", "warning")
            return
        count = self.ctx.downloads.enqueue(self.detail.id, self.detail.title, chapters)
        if count:
            self.ctx.toast(f"已加入 {count} 个章节到下载队列", "success")

    def _download_all(self) -> None:
        if not self.detail or not self.detail.chapters:
            return
        if len(self.detail.chapters) > 30 and self.ctx.settings.get("confirm_batch", True):
            ok = ConfirmDialog.ask(
                self.ctx.window,
                "下载全部章节",
                f"《{self.detail.display_title}》共有 {len(self.detail.chapters)} 话，"
                "全部加入下载队列可能需要较长时间，确定继续吗？",
                "开始下载",
            )
            if not ok:
                return
        count = self.ctx.downloads.enqueue(self.detail.id, self.detail.title, self.detail.chapters)
        if count:
            self.ctx.toast(f"已加入 {count} 个章节到下载队列", "success")

    def _on_cell_double_clicked(self, row: int, _column: int) -> None:
        if not self.detail or row >= len(self.detail.chapters):
            return
        self._open_reader(self.detail.chapters[row])

    def _read_current_row(self) -> None:
        if not self.detail or not self.detail.chapters:
            return
        row = self.table.currentRow()
        if row < 0 or row >= len(self.detail.chapters):
            self.ctx.toast("请先在章节目录中选择一章", "warning")
            return
        self._open_reader(self.detail.chapters[row])

    def _open_reader(
        self,
        chapter: ChapterInfo | None = None,
        initial_position: tuple[int, int] | None = None,
    ) -> None:
        if not self.detail or not self.detail.chapters:
            self.ctx.toast("该作品暂无可阅读章节", "warning")
            return
        if chapter is None:
            selected = self._selected_chapters()
            chapter = selected[0] if len(selected) == 1 else self.detail.chapters[0]
        index = next(
            (i for i, item in enumerate(self.detail.chapters) if item.photo_id == chapter.photo_id),
            0,
        )
        page_index, offset = initial_position or (0, 0)
        self.reader_pane.open(self.detail, index, initial_position)
        self.ctx.history.record(
            self.detail.id,
            self.detail.display_title,
            self.detail.cover_url,
            chapter.photo_id,
            index,
            chapter.display_name,
            page_index,
            offset,
        )
        self.view_stack.setCurrentWidget(self.reader_pane)
        self.reader_pane.setFocus()

    def open_online_history(self, entry) -> None:
        if not getattr(entry, "chapter_photo_id", ""):
            # Account watch-history entries only know the album; open the
            # detail page instead of guessing a chapter.
            self._pending_history = None
            if not self.detail or self.detail.id != str(entry.album_id):
                self.load(str(entry.album_id), from_page="reading")
            return
        if not self.detail or self.detail.id != str(entry.album_id):
            self._pending_history = entry
            self.load(str(entry.album_id), from_page="reading")
            return
        chapter = next(
            (item for item in self.detail.chapters if item.photo_id == entry.chapter_photo_id),
            None,
        )
        if chapter is None and self.detail.chapters:
            chapter = self.detail.chapters[min(entry.chapter_index, len(self.detail.chapters) - 1)]
        if chapter is not None:
            self._open_reader(chapter, (entry.page_index, entry.offset))

    def _open_pending_history(self) -> None:
        entry = self._pending_history
        self._pending_history = None
        if (
            entry is not None
            and getattr(entry, "chapter_photo_id", "")
            and self.detail
            and self.detail.id == str(entry.album_id)
        ):
            chapter = next(
                (item for item in self.detail.chapters if item.photo_id == entry.chapter_photo_id),
                None,
            )
            if chapter is None and self.detail.chapters:
                chapter = self.detail.chapters[min(entry.chapter_index, len(self.detail.chapters) - 1)]
            if chapter is not None:
                self._open_reader(chapter, (entry.page_index, entry.offset))

    def _on_reader_position(self, page_index: int, offset: int) -> None:
        chapter = self.reader_pane.chapter
        detail = self.detail
        if detail is None or chapter is None:
            return
        self.ctx.history.update_position(
            detail.id,
            chapter.photo_id,
            self.reader_pane.chapter_index,
            chapter.display_name,
            page_index,
            offset,
        )

    def _on_reader_chapter(self, index: int) -> None:
        chapter = self.reader_pane.chapter
        detail = self.detail
        if detail is None or chapter is None:
            return
        self.ctx.history.update_position(
            detail.id,
            chapter.photo_id,
            index,
            chapter.display_name,
            0,
            0,
        )

    def save_reading_position(self) -> None:
        if (
            self.reader_pane
            and self.reader_pane.chapter
            and self.view_stack.currentWidget() is self.reader_pane
            and self.reader_pane.pages
        ):
            self._on_reader_position(*self.reader_pane.position())

    def _close_reader(self) -> None:
        self.save_reading_position()
        self.reader_pane.stop()
        self.view_stack.setCurrentWidget(self.scroll)

    def _copy_id(self) -> None:
        if self.detail:
            QGuiApplication.clipboard().setText(self.detail.id)
            self.ctx.toast(f"已复制 JM{self.detail.id}", "success")
