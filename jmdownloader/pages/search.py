"""Search page — results are whole-album only; reading and chapter choice live on the detail page."""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..config import SORT_OPTIONS, SEARCH_TYPES, TIME_OPTIONS
from ..context import AppContext
from ..models import SearchResult
from ..theme import icon
from ..widgets.base import SegmentedControl, Spinner, label, text_button
from ..widgets.cards import SearchResultCard
from ..widgets.feedback import PageHeader
from ..widgets.layout import GridColumnsLayout
from ..widgets.tag_filter import TagFilterBar
from ..workers import run_async


class SearchPage(QWidget):
    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._query = ""
        self._cards: list[SearchResultCard] = []
        self._loading = False
        self._token = 0
        self._last_result: SearchResult | None = None
        self._tag_timer = QTimer(self)
        self._tag_timer.setSingleShot(True)
        self._tag_timer.setInterval(240)
        self._tag_timer.timeout.connect(self._apply_tag_filters)
        self._build()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(30, 24, 30, 22)
        outer.setSpacing(14)

        self.header = PageHeader(
            "搜索作品",
            "输入作品名、作者或 JM 编号；点击卡片查看详情，或直接下载整本",
        )
        self.count_label = label("", "dim")
        self.header.add_widget(self.count_label)
        outer.addWidget(self.header)

        filters = QFrame()
        filters.setProperty("card", "soft")
        fl = QHBoxLayout(filters)
        fl.setContentsMargins(12, 10, 12, 10)
        fl.setSpacing(10)
        self.type_control = SegmentedControl([(name, str(value)) for name, value in SEARCH_TYPES])
        self.type_control.set_value("0")
        self.type_control.changed.connect(lambda _v: self._research())
        fl.addWidget(self.type_control)
        fl.addSpacing(6)
        self.sort_combo = QComboBox()
        for text, value in SORT_OPTIONS:
            self.sort_combo.addItem(text, value)
        self.sort_combo.setFixedWidth(124)
        self.sort_combo.currentIndexChanged.connect(lambda _i: self._research())
        self.time_combo = QComboBox()
        for text, value in TIME_OPTIONS:
            self.time_combo.addItem(text, value)
        self.time_combo.setFixedWidth(118)
        self.time_combo.currentIndexChanged.connect(lambda _i: self._research())
        fl.addWidget(label("排序", "dim"))
        fl.addWidget(self.sort_combo)
        fl.addWidget(label("时间", "dim"))
        fl.addWidget(self.time_combo)
        fl.addStretch(1)
        outer.addWidget(filters)

        self.tag_filter = TagFilterBar(self)
        self.tag_filter.changed.connect(self._on_tags_changed)
        outer.addWidget(self.tag_filter)

        self.stack = QStackedWidget()
        self.stack.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.stack.addWidget(self._build_loading())
        self.stack.addWidget(self._build_empty())
        self.stack.addWidget(self._build_results())
        self.stack.setCurrentIndex(1)
        outer.addWidget(self.stack, 1)

    def _build_loading(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setAlignment(Qt.AlignCenter)
        layout.setSpacing(12)
        self.loading_spinner = Spinner(30)
        self.loading_label = label("正在搜索 JM 作品…", "muted")
        layout.addWidget(self.loading_spinner, 0, Qt.AlignHCenter)
        layout.addWidget(self.loading_label, 0, Qt.AlignHCenter)
        return page

    def _build_empty(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(30, 30, 30, 60)
        layout.setAlignment(Qt.AlignCenter)
        layout.setSpacing(12)
        badge = QLabel()
        badge.setFixedSize(78, 78)
        badge.setAlignment(Qt.AlignCenter)
        badge.setPixmap(icon("search", "#E8843C", 34).pixmap(34, 34))
        badge.setStyleSheet(
            "background: rgba(58, 38, 29, 9); border: 1px solid rgba(58, 38, 29, 15); border-radius: 23px;"
        )
        layout.addWidget(badge, 0, Qt.AlignHCenter)
        self.empty_title = label("搜索你想看的作品", "h2")
        self.empty_title.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.empty_title)
        self.empty_sub = label(
            "可以输入作品名、作者名，也可以直接输入 JM 编号跳转到详情页。",
            "muted",
        )
        self.empty_sub.setAlignment(Qt.AlignCenter)
        self.empty_sub.setWordWrap(False)
        layout.addWidget(self.empty_sub, 0, Qt.AlignHCenter)
        layout.addSpacing(6)
        chips = QHBoxLayout()
        chips.setSpacing(8)
        chips.addStretch(1)
        for text in ("无修正", "MANA", "秘密教學", "全彩", "中文"):
            btn = text_button(text, None, cls="chip")
            btn.clicked.connect(lambda _c=False, q=text: self.ctx.go_tag_search(q))
            chips.addWidget(btn)
        chips.addStretch(1)
        layout.addLayout(chips)
        tip = label("小提示：按 Ctrl + K 随时聚焦搜索框，Enter 立即搜索", "dim")
        tip.setAlignment(Qt.AlignCenter)
        layout.addWidget(tip)
        return page

    def _build_results(self) -> QWidget:
        self.result_scroll = QScrollArea()
        self.result_scroll.setWidgetResizable(True)
        self.result_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.result_container = QWidget()
        self.result_grid = GridColumnsLayout(
            self.result_container, columns=3, margin=0, h_spacing=16, v_spacing=16
        )
        self.result_scroll.setWidget(self.result_container)
        return self.result_scroll

    # ------------------------------------------------------------------
    def on_show(self) -> None:
        pass

    def search(
        self,
        query: str,
        search_type: int | None = None,
        *,
        reset_filters: bool = False,
    ) -> None:
        query = (query or "").strip()
        self._query = query
        if reset_filters:
            self.tag_filter.clear(emit=False)
        if search_type is not None:
            self.type_control.set_value(str(search_type))
        from ..gallery.tags_cn import translate_tag

        tag_queries = self.tag_filter.selected_queries()
        tag_names = self.tag_filter.selected_names()
        tag_text = " · ".join(
            translate_tag(query) or name
            for name, query in zip(tag_names, tag_queries)
        )
        if not query and not tag_queries:
            self._show_intro()
            return
        self._tag_timer.stop()
        self._token += 1
        token = self._token
        self._loading = True
        self._clear_cards()
        self.count_label.setText("")
        self.stack.setCurrentIndex(0)
        self.loading_spinner.start()
        if query and tag_queries:
            self.header.subtitle.setText(
                f"正在检索「{query}」并筛选标签「{tag_text}」"
            )
            self.loading_label.setText(f"正在检索「{query}」…")
        elif tag_queries:
            self.header.subtitle.setText(f"正在浏览标签「{tag_text}」的作品")
            self.loading_label.setText("正在浏览所选标签的作品…")
        else:
            self.header.subtitle.setText(f"正在检索「{query}」的相关作品")
            self.loading_label.setText(f"正在检索「{query}」…")
        current_type = int(self.type_control.value() or "0")
        order_by = self.sort_combo.currentData() or "mr"
        time_range = self.time_combo.currentData() or "a"

        def done(result: SearchResult) -> None:
            if token != self._token:
                return
            self._loading = False
            self.loading_spinner.stop()
            self._last_result = result
            if result.single_album_id:
                self.ctx.open_detail(result.single_album_id, from_page="search")
                return
            if query and tag_queries:
                self.header.subtitle.setText(
                    f"「{query}」· 标签：{tag_text} · 共 {result.total:,} 部作品"
                )
            elif tag_queries:
                self.header.subtitle.setText(
                    f"标签：{tag_text} · 共 {result.total:,} 部作品"
                )
            else:
                self.header.subtitle.setText(
                    f"「{query}」的搜索结果 · 共 {result.total:,} 部作品"
                )
            if tag_queries:
                self.count_label.setText(
                    f"{result.total:,} 个结果 · 已选 {len(tag_queries)} 个标签"
                )
            else:
                self.count_label.setText(f"{result.total:,} 个结果")
            if not result.albums:
                self.stack.setCurrentIndex(1)
                if tag_queries:
                    self.empty_title.setText("没有匹配所选标签的作品")
                    self.empty_sub.setText(
                        "试试减少标签数量，或更换关键词、排序与时间范围。"
                    )
                else:
                    self.empty_title.setText("没有找到相关作品")
                    self.empty_sub.setText(
                        "换一个关键词试试，或检查是否开启了内容过滤。"
                    )
                return
            self._render(result)

        def fail(message: str) -> None:
            if token != self._token:
                return
            self._loading = False
            self.loading_spinner.stop()
            self.stack.setCurrentIndex(1)
            self.empty_title.setText("搜索失败")
            self.empty_sub.setText(message)
            self.header.subtitle.setText("搜索请求失败，请稍后重试")
            self.ctx.toast(message, "error", 3500)

        run_async(
            self.ctx.service.search,
            query,
            1,
            search_type=current_type,
            order_by=order_by,
            time_range=time_range,
            tags=tag_queries,
            on_result=done,
            on_error=fail,
        )

    def _show_intro(self) -> None:
        self._tag_timer.stop()
        self._token += 1
        self._loading = False
        self.loading_spinner.stop()
        self.stack.setCurrentIndex(1)
        self.empty_title.setText("搜索你想看的作品")
        self.empty_sub.setText(
            "可以输入作品名、作者名，也可以直接输入 JM 编号跳转到详情页；"
            "也可以在上方选择标签，实时筛选作品。"
        )
        self.header.subtitle.setText("输入作品名、作者或 JM 编号")
        self.count_label.setText("")
        self._clear_cards()

    def _on_tags_changed(self) -> None:
        # Debounced so that quickly toggling several tags triggers one request.
        # The previous results are hidden immediately so the page never mixes
        # old results with the newly selected chip state.
        if not self._query and not self.tag_filter.is_filtering():
            self._tag_timer.stop()
            self._show_intro()
            return
        self._token += 1
        self._clear_cards()
        self.count_label.setText("正在应用标签…")
        self.header.subtitle.setText("正在更新标签筛选结果…")
        self.stack.setCurrentIndex(0)
        self.loading_spinner.start()
        self.loading_label.setText("正在应用标签筛选…")
        self._tag_timer.start()

    def _apply_tag_filters(self) -> None:
        if self._query or self.tag_filter.is_filtering():
            self.search(self._query)
        else:
            self._show_intro()

    def _research(self) -> None:
        if self._query or self.tag_filter.is_filtering():
            self.search(self._query)

    def _render(self, result: SearchResult) -> None:
        self.stack.setCurrentIndex(2)
        self._clear_cards()
        for album in result.albums:
            card = SearchResultCard(album, self.result_container)
            card.open_requested.connect(lambda aid: self.ctx.open_detail(aid, from_page="search"))
            card.whole_download_requested.connect(
                lambda aid, title=album.display_title: self.ctx.download_album(aid, title)
            )
            card.tag_requested.connect(self.ctx.go_tag_search)
            self.result_grid.addWidget(card)
            self._cards.append(card)
        self.result_container.adjustSize()
        self.result_grid.invalidate()
        self.result_container.update()

    def _clear_cards(self) -> None:
        while self.result_grid.count():
            self.result_grid.takeAt(0)
        for card in self._cards:
            card.setParent(None)
            card.deleteLater()
        self._cards.clear()
