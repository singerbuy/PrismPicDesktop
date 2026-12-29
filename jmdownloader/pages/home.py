"""Home page: two persistent filter rows + uniform 6-column album grid."""
from __future__ import annotations

from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QScrollArea, QVBoxLayout, QWidget,
)

from ..context import AppContext
from ..widgets.base import icon_button, label, text_button
from ..widgets.home_filter import FilterChipRow
from ..widgets.masonry import MasonryLayout
from ..widgets.waterfall_card import WaterfallAlbumCard
from ..workers import run_async


class _WaterfallCanvas(QWidget):
    """Container whose height follows the masonry layout."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("WaterfallCanvas")
        # Fixed 6-column uniform grid at every window size.
        self.masonry = MasonryLayout(
            self, columns=6, min_column_width=80, h_spacing=12, v_spacing=14, margin=20
        )
        self._last_height = -1

    def sync_height(self) -> None:
        height = self.masonry.heightForWidth(self.width())
        if height != self._last_height:
            self._last_height = height
            self.setMinimumHeight(height)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.sync_height()


class HomePage(QWidget):
    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._category = str(ctx.settings.get("jm_category_slug", "0") or "0")
        self._tags = [
            str(t).strip()
            for t in (ctx.settings.get("jm_tags", []) or [])
            if str(t).strip()
        ]
        self._catalog = ctx.service.filter_options_cached()
        self._category_slugs: dict[str, str] = {}
        self._category_names: dict[str, str] = {}
        self._page = 1
        self._page_count = 1
        self._token = 0
        self._loading = False
        self._loaded = False
        self._reload_pending = False
        self._filter_visible = True
        self._last_scroll_y = 0
        self._cards: list[WaterfallAlbumCard] = []
        self._build()
        self._sync_catalog_rows()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # Two persistent rows: 分类 (single-select) + 标签 (multi-select).
        self.filter_panel = QFrame()
        self.filter_panel.setObjectName("TopBar")
        panel_layout = QVBoxLayout(self.filter_panel)
        panel_layout.setContentsMargins(20, 6, 20, 6)
        panel_layout.setSpacing(2)

        category_row = QHBoxLayout()
        category_row.setContentsMargins(0, 0, 0, 0)
        category_row.setSpacing(8)
        caption_cat = label("分类", "dim")
        caption_cat.setFixedWidth(34)
        category_row.addWidget(caption_cat)
        self.category_bar = FilterChipRow(exclusive=True, parent=self.filter_panel)
        self.category_bar.selection_changed.connect(self._on_category_selected)
        category_row.addWidget(self.category_bar, 1)
        self.clear_btn = text_button("清除", "close", cls="ghost", icon_size=11)
        self.clear_btn.clicked.connect(self.clear_filters)
        category_row.addWidget(self.clear_btn)
        self.count_label = label("最新漫画", "dim")
        category_row.addWidget(self.count_label)
        self.refresh_btn = icon_button("refresh", "刷新", size=15, button_size=30, cls="ghost")
        self.refresh_btn.clicked.connect(self.refresh)
        category_row.addWidget(self.refresh_btn)
        panel_layout.addLayout(category_row)

        tag_row = QHBoxLayout()
        tag_row.setContentsMargins(0, 0, 0, 0)
        tag_row.setSpacing(8)
        caption_tag = label("标签", "dim")
        caption_tag.setFixedWidth(34)
        tag_row.addWidget(caption_tag)
        self.tag_bar = FilterChipRow(
            allow_custom=True,
            on_toast=lambda message: self.ctx.toast(message, "warning"),
            on_custom_tags_changed=self._save_custom_tags,
            parent=self.filter_panel,
        )
        self.tag_bar.selection_changed.connect(self._on_tags_selected)
        tag_row.addWidget(self.tag_bar, 1)
        panel_layout.addLayout(tag_row)
        outer.addWidget(self.filter_panel)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.canvas = _WaterfallCanvas()
        self.scroll.setWidget(self.canvas)
        self.scroll.verticalScrollBar().valueChanged.connect(self._on_scroll)
        outer.addWidget(self.scroll, 1)

        self.status = QLabel(self.scroll.viewport())
        self.status.setObjectName("HomeStatus")
        self.status.setAlignment(Qt.AlignCenter)
        self.status.setWordWrap(True)
        self.status.setStyleSheet(
            "color: #8C6B5A; background: transparent; font-size: 13px;"
        )
        self.status.hide()
        self._update_header()
        self.canvas.sync_height()

    def _sync_catalog_rows(self) -> None:
        types = self._catalog.get("types", []) or []
        names: list[str] = []
        self._category_slugs.clear()
        self._category_names.clear()
        for item in types:
            slug = str(item.get("slug") or item.get("id") or "0").strip() or "0"
            name = str(item.get("name") or slug).strip()
            if not name or name in self._category_slugs:
                continue
            self._category_slugs[name] = slug
            self._category_names[slug] = name
            names.append(name)
        if not names:
            names = ["全部"]
            self._category_slugs["全部"] = "0"
            self._category_names["0"] = "全部"
        custom_tags = self._custom_tags()
        with QSignalBlocker(self.category_bar), QSignalBlocker(self.tag_bar):
            self.category_bar.set_items(names)
            self.category_bar.set_selected(
                [self._category_names.get(self._category, "全部")]
            )
            self.tag_bar.set_items(self._catalog.get("tags", []) or [], custom_tags)
            self.tag_bar.set_selected(self._tags)
        self._update_header()

    def _custom_tags(self) -> list[str]:
        return [
            str(t).strip()
            for t in (self.ctx.settings.get("jm_custom_tags", []) or [])
            if str(t).strip()
        ]

    def _save_custom_tags(self, tags: list[str]) -> None:
        self.ctx.settings.set("jm_custom_tags", list(tags))
        self.ctx.settings.save()

    def _update_header(self) -> None:
        has_filter = self._category != "0" or bool(self._tags)
        self.clear_btn.setVisible(has_filter)

    def _save_filter_state(self) -> None:
        self.ctx.settings.set("jm_category_slug", self._category)
        self.ctx.settings.set("jm_tags", list(self._tags))
        self.ctx.settings.save()

    # -- selection callbacks --------------------------------------------
    def _on_category_selected(self, names: list[str]) -> None:
        slug = self._category_slugs.get(names[0], "0") if names else "0"
        if slug == self._category:
            return
        self._category = slug
        self._update_header()
        self._save_filter_state()
        self._reset_scroll_and_filter()
        self.load(reset=True)

    def _on_tags_selected(self, tags: list[str]) -> None:
        cleaned: list[str] = []
        for tag in tags:
            if tag not in cleaned:
                cleaned.append(tag)
        if cleaned == self._tags:
            return
        self._tags = cleaned
        self._update_header()
        self._save_filter_state()
        self._reset_scroll_and_filter()
        self.load(reset=True)

    def _reset_scroll_and_filter(self) -> None:
        self._set_filter_visible(True)
        bar = self.scroll.verticalScrollBar()
        with QSignalBlocker(bar):
            bar.setValue(0)
        self._last_scroll_y = 0

    # -- scroll show / hide ---------------------------------------------
    def _on_scroll(self, value: int) -> None:
        delta = value - self._last_scroll_y
        if abs(delta) >= 4:
            self._last_scroll_y = value
            if delta > 0 and value > 24:
                self._set_filter_visible(False)
            elif delta < 0:
                self._set_filter_visible(True)
        self._maybe_load_more(value)

    def _set_filter_visible(self, visible: bool) -> None:
        if visible == self._filter_visible:
            return
        self._filter_visible = visible
        bar = self.scroll.verticalScrollBar()
        with QSignalBlocker(bar):
            self.filter_panel.setVisible(visible)
            self._last_scroll_y = bar.value()

    # -- public ---------------------------------------------------------
    def on_show(self) -> None:
        if not self._loaded and not self._loading:
            self.load(reset=True)
        run_async(self.ctx.service.filter_options, on_result=self._on_catalog)

    def _on_catalog(self, catalog: dict) -> None:
        if not isinstance(catalog, dict):
            return
        self._catalog = catalog
        self._sync_catalog_rows()

    def refresh(self) -> None:
        self.load(reset=True)

    def select_category(self, category_id: str) -> None:
        slug = str(category_id or "0").strip() or "0"
        if slug.isdigit() and slug != "0":
            slug = self._category_names.get(slug, slug)
            for key, value in self._category_slugs.items():
                if self._catalog_types_id(key) == category_id:
                    slug = value
                    break
        name = self._category_names.get(slug, "全部")
        with QSignalBlocker(self.category_bar):
            self.category_bar.set_selected([name])
        self._on_category_selected([name])

    def _catalog_types_id(self, name: str) -> str:
        for item in self._catalog.get("types", []) or []:
            if str(item.get("name") or "") == name:
                return str(item.get("id") or "")
        return ""

    def set_tags(self, tags: list[str]) -> None:
        with QSignalBlocker(self.tag_bar):
            self.tag_bar.set_selected(tags)
        self._on_tags_selected(list(self.tag_bar.selected))

    def clear_filters(self) -> None:
        with QSignalBlocker(self.category_bar), QSignalBlocker(self.tag_bar):
            self.category_bar.set_selected([])
            self.tag_bar.set_selected([])
        self._category = "0"
        self._tags = []
        self._update_header()
        self._save_filter_state()
        self._reset_scroll_and_filter()
        self.load(reset=True)

    # -- data -----------------------------------------------------------
    def load(self, *, reset: bool = False) -> None:
        if self._loading:
            if reset:
                self._reload_pending = True
            return
        if reset:
            self._token += 1
            self._page = 1
            self._clear_cards()
            self.canvas.sync_height()
        elif self._page >= self._page_count:
            return
        page = 1 if reset else self._page + 1
        token = self._token
        self._loading = True
        self.refresh_btn.setEnabled(False)
        if reset:
            self.count_label.setText("正在加载…")
            self._show_status("正在加载漫画…")
        else:
            self._show_status("")

        def done(result) -> None:
            if token != self._token:
                return
            self._loading = False
            self._loaded = True
            self.refresh_btn.setEnabled(True)
            self._apply_result(result, page)
            self._flush_reload()

        def fail(message: str) -> None:
            if token != self._token:
                return
            self._loading = False
            self.refresh_btn.setEnabled(True)
            if self._cards:
                self.ctx.toast(message, "error", 3200)
                self._show_status("")
            else:
                self._show_status(f"加载失败：{message}\n点击右上角刷新重试")
            self._flush_reload()

        if self._tags:
            fn = self.ctx.service.filter_search
            args = (self._category, list(self._tags), page)
        else:
            fn = self.ctx.service.category
            args = (self._category, page)
        run_async(
            fn,
            *args,
            order_by="mr",
            time_range="a",
            on_result=done,
            on_error=fail,
        )

    def _flush_reload(self) -> None:
        if self._reload_pending:
            self._reload_pending = False
            QTimer.singleShot(0, lambda: self.load(reset=True))

    def _apply_result(self, result, page: int) -> None:
        albums = list(getattr(result, "albums", []) or [])
        self._page = page
        self._page_count = max(1, int(getattr(result, "page_count", 1) or 1))
        if page == 1:
            self._clear_cards()
        new_cards: list[WaterfallAlbumCard] = []
        for album in albums:
            card = WaterfallAlbumCard(album, self.canvas)
            card.opened.connect(lambda aid: self.ctx.open_detail(aid, from_page="home"))
            new_cards.append(card)
        self._cards.extend(new_cards)
        self.canvas.masonry.addWidgets(new_cards)
        self.canvas.sync_height()

        total = int(getattr(result, "total", 0) or 0)
        shown = len(self._cards)
        self.count_label.setText(f"已加载 {shown}" + (f" / {total:,}" if total else ""))
        if not shown:
            self._show_status("暂无作品，调整筛选或稍后刷新")
        else:
            self._show_status("")
        self.canvas.updateGeometry()
        QTimer.singleShot(0, self.canvas.sync_height)

    def _has_more(self) -> bool:
        return self._loaded and self._page < self._page_count

    def _maybe_load_more(self, value: int) -> None:
        if self._loading or not self._has_more() or not self._cards:
            return
        bar = self.scroll.verticalScrollBar()
        if bar.maximum() > 0 and value >= bar.maximum() - 600:
            self.load(reset=False)

    def _show_status(self, text: str) -> None:
        self.status.setText(text)
        self.status.setVisible(bool(text))
        self._position_status()

    def _position_status(self) -> None:
        viewport = self.scroll.viewport()
        self.status.adjustSize()
        self.status.setFixedWidth(max(280, viewport.width() - 80))
        self.status.move(
            max(20, (viewport.width() - self.status.width()) // 2),
            max(60, (viewport.height() - self.status.height()) // 2),
        )

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._position_status()
        QTimer.singleShot(0, self.canvas.sync_height)

    def _clear_cards(self) -> None:
        for card in self._cards:
            self.canvas.masonry.removeWidget(card)
            card.setParent(None)
            card.deleteLater()
        self._cards.clear()
