"""Cosplay page: home-style uniform 6-column grid across Cosplay sources.

No category/tag filter bar - browsing and searching use the shared top search
box only.  Results from Cosplaytele, Hentai Cosplay and MissKon (cosplay tag
only) are interleaved page by page.  Clicking a card opens the existing gallery
viewer so zoom, fullscreen, album strip and video playback stay unchanged.
"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QLabel, QScrollArea, QVBoxLayout, QWidget

from ..context import AppContext
from ..gallery.errors import CapabilityUnavailable
from ..gallery.adapters.cosplaytele import CosplayteleAdapter
from ..gallery.adapters.hentaicosplay import HentaiCosplayAdapter
from ..gallery.adapters.misskon import MisskonAdapter
from ..gallery.models import GalleryPage, GalleryPost, SearchQuery
from ..models import AlbumSummary
from ..widgets.masonry import MasonryLayout
from ..widgets.viewer import GalleryViewerDialog
from ..widgets.waterfall_card import CosplayCard
from ..workers import run_async
from .home import _WaterfallCanvas

log = logging.getLogger(__name__)

SITE_ID = CosplayteleAdapter.id
COSPLAY_SITES = (
    CosplayteleAdapter.id,
    HentaiCosplayAdapter.id,
    MisskonAdapter.id,
)


def _interleave(groups: list[list[GalleryPost]]) -> list[GalleryPost]:
    """Round-robin merge so every source appears near the top of the grid."""
    merged: list[GalleryPost] = []
    index = 0
    while True:
        added = False
        for group in groups:
            if index < len(group):
                merged.append(group[index])
                added = True
        if not added:
            return merged
        index += 1


class _StatusLabel(QLabel):
    clicked = Signal()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


def _album_summary(post: GalleryPost) -> AlbumSummary:
    title = str(post.title or "").strip() or f"Cosplay #{post.id}"
    return AlbumSummary(
        id=post.id,
        title=title,
        tags=list(post.tags),
        category="Cosplay",
        cover_url=post.preview_url or post.sample_url or post.file_url,
        raw={"title": title, "tags": list(post.tags)},
    )


class CosplayPage(QWidget):
    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.gallery = ctx.gallery
        self._query = str(ctx.settings.get("cosplay_query", "") or "").strip()
        self._page = 1
        self._has_more = True
        self._loading = False
        self._token = 0
        self._initialized = False
        self._posts: list[GalleryPost] = []
        self._cards: list[CosplayCard] = []
        self._viewer: GalleryViewerDialog | None = None
        self._build()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.canvas = _WaterfallCanvas()
        self.scroll.setWidget(self.canvas)
        self.scroll.verticalScrollBar().valueChanged.connect(self._on_scroll)
        outer.addWidget(self.scroll, 1)

        self.status = _StatusLabel(self.scroll.viewport())
        self.status.setObjectName("HomeStatus")
        self.status.setAlignment(Qt.AlignCenter)
        self.status.setWordWrap(True)
        self.status.setCursor(Qt.PointingHandCursor)
        self.status.setStyleSheet(
            "color: #8C6B5A; background: transparent; font-size: 13px;"
        )
        self.status.clicked.connect(self.refresh)
        self.status.hide()
        self._position_status()

    # ------------------------------------------------------------------
    def on_show(self) -> None:
        if not self._initialized:
            self._initialized = True
            self._reload()
        win = self.window()
        edit = getattr(win, "search_edit", None)
        if edit is not None and edit.text().strip() != self._query:
            edit.setText(self._query)

    def start_search(self, text: str | None = None) -> None:
        """Triggered by the shared top search bar in cosplay mode."""
        self._query = (text if text is not None else self._query).strip()
        self.ctx.settings.set("cosplay_query", self._query)
        self.ctx.settings.save()
        self._initialized = True
        self._reload()

    def refresh(self) -> None:
        self._reload()

    def focus_search(self) -> None:
        win = self.window()
        edit = getattr(win, "search_edit", None)
        if edit is not None:
            edit.setFocus(Qt.ShortcutFocusReason)
            edit.selectAll()

    def handle_escape(self) -> bool:
        win = self.window()
        edit = getattr(win, "search_edit", None)
        if edit is not None and edit.hasFocus():
            edit.clearFocus()
            return True
        return False

    # -- data -----------------------------------------------------------
    def _reload(self) -> None:
        self._token += 1
        self._page = 1
        self._has_more = True
        self._loading = False
        self._clear_cards()
        self._reset_scroll()
        self._show_status("正在加载 Cosplay…")
        self._load_page(1)

    def _load_page(self, page: int) -> None:
        if self._loading:
            return
        page = max(1, int(page))
        self._loading = True
        token = self._token
        query = SearchQuery(tags=self._query, page=page, rating="all")

        def done(result: GalleryPage) -> None:
            if token != self._token:
                return
            self._loading = False
            items = list(getattr(result, "posts", []) or [])
            self._page = max(1, int(getattr(result, "page", page) or page))
            self._has_more = bool(getattr(result, "has_more", False) and items)
            if items:
                self._append(items)
            self._show_status(
                "没有找到匹配的 Cosplay 作品"
                if page == 1 and not items
                else ""
            )

        def fail(message: str) -> None:
            if token != self._token:
                return
            self._loading = False
            self._show_status(f"加载失败：{message}（点击重试）" if not self._posts else "")

        run_async(
            self._fetch_page,
            query,
            on_result=done,
            on_error=fail,
            pool=self.gallery.pool,
        )

    def _fetch_page(self, query: SearchQuery) -> GalleryPage:
        groups: list[list[GalleryPost]] = []
        has_more = False
        errors: list[str] = []
        with ThreadPoolExecutor(max_workers=len(COSPLAY_SITES)) as pool:
            futures = {
                site: pool.submit(self.gallery.adapter(site).search, query)
                for site in COSPLAY_SITES
            }
            for site, future in futures.items():
                try:
                    result = future.result()
                except Exception as exc:
                    errors.append(f"{self.gallery.adapter(site).name}: {exc}")
                    continue
                items = list(getattr(result, "posts", []) or [])
                if items:
                    groups.append(items)
                has_more = has_more or bool(getattr(result, "has_more", False))
        if not groups:
            raise CapabilityUnavailable("；".join(errors) or "Cosplay 站点暂无内容")
        if errors:
            log.warning("cosplay partial source failure: %s", "; ".join(errors))
        return GalleryPage(
            posts=tuple(_interleave(groups)),
            page=query.page,
            has_more=has_more,
            total=0,
        )

    def _append(self, posts: list[GalleryPost]) -> None:
        new_cards: list[CosplayCard] = []
        for post in posts:
            try:
                referer = self.gallery.adapter(post.site).referer
            except Exception:
                referer = self.gallery.adapter(SITE_ID).referer
            self._posts.append(post)
            card = CosplayCard(
                _album_summary(post),
                self.gallery.thumbs,
                post,
                referer=referer,
                parent=self.canvas,
            )
            card.opened.connect(
                lambda _album_id, p=post: self._open_viewer(p)
            )
            new_cards.append(card)
            self._cards.append(card)
        self.canvas.masonry.addWidgets(new_cards)
        self.canvas.masonry.setGeometry(self.canvas.contentsRect())
        self.canvas.sync_height()

    def _reset_scroll(self) -> None:
        bar = self.scroll.verticalScrollBar()
        bar.blockSignals(True)
        bar.setValue(bar.minimum())
        bar.blockSignals(False)

    def _on_scroll(self, value: int) -> None:
        self._maybe_load_more(value)

    def _maybe_load_more(self, value: int) -> None:
        if self._loading or not self._has_more or not self._cards:
            return
        bar = self.scroll.verticalScrollBar()
        if bar.maximum() > 0 and value >= bar.maximum() - 600:
            self._load_page(self._page + 1)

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

    def _clear_cards(self) -> None:
        self.canvas.masonry.clear()
        for card in self._cards:
            card.setParent(None)
            card.deleteLater()
        self._cards.clear()
        self._posts.clear()

    # -- viewer ---------------------------------------------------------
    def _open_viewer(self, post: GalleryPost) -> None:
        index = next(
            (i for i, item in enumerate(self._posts) if item.key == post.key), 0
        )
        adapter = self.gallery.adapter(post.site)
        dialog = GalleryViewerDialog(
            self.ctx, adapter.name, self._posts, index, self
        )
        dialog.tag_search_requested.connect(self.start_search)
        previous = self._viewer
        self._viewer = dialog
        if previous is not None:
            try:
                previous.deleteLater()
            except RuntimeError:
                pass
        dialog.exec()
