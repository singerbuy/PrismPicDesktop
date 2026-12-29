"""The Gynodiversity ("多样性") gallery module.

It deliberately keeps the controls and viewer model of the source site:
three main views, optional contributor requirements, the website's sort /
page-size / thumbnail-size options, square thumbnails, and a viewer that can
show one, two or three shots of the same contributor side by side.
"""
from __future__ import annotations

import logging
import math
import random
from urllib.parse import urlencode

from PySide6.QtCore import QEvent, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ..context import AppContext
from ..gallery.adapters.gynodiversity import (
    ACCESS_URL,
    BASE,
    GALLERY_URL,
    VIEW_CODES,
    VIEW_LABELS_CN,
    VIEW_SORTS,
)
from ..gallery.errors import (
    CapabilityUnavailable,
    GalleryError,
    SiteChallengeError,
)
from ..gallery.models import FetchResult, SearchQuery
from ..widgets.base import Spinner, label, text_button
from ..widgets.diversity import DiversityTile, DiversityViewerDialog
from ..widgets.feedback import PageHeader
from ..widgets.layout import GridColumnsLayout
from ..workers import run_async

log = logging.getLogger(__name__)
SITE_ID = "gynodiversity"
VIEW_ORDER = {code: index for index, code in enumerate(VIEW_CODES)}
GRID_COLUMNS = 6
GRID_ROWS = 4
GRID_PAGE_SIZE = GRID_COLUMNS * GRID_ROWS
SORT_LABELS = (("最新发布", "newest"), ("最早发布", "oldest"), ("随机选择", "random"))


class DiversityPage(QWidget):
    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.gallery = ctx.gallery
        self.adapter = self.gallery.adapter(SITE_ID)
        self._view = "VA"
        self._requires: set[str] = set()
        self._sort = "newest"
        self._size = GRID_PAGE_SIZE
        self._seed = 0
        self._page = 1
        self._total = 0
        self._contributors = 0
        self._page_count = 1
        self._loading = False
        self._token = 0
        self._posts: list = []
        self._tiles: list[DiversityTile] = []
        self._viewer: DiversityViewerDialog | None = None
        self._initialized = False
        self._syncing = False
        self._verifying = False
        self._auto_verified: set[str] = set()
        self._last_challenge_url = ""
        self._build()
        self._load_state()
        self.scroll.viewport().installEventFilter(self)

    # ------------------------------------------------------------------
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        content = QWidget()
        content.setObjectName("DiversityContent")
        self.content = content
        self.layout_ = QVBoxLayout(content)
        self.layout_.setContentsMargins(30, 24, 30, 40)
        self.layout_.setSpacing(14)

        header = PageHeader(
            "多样性",
            "Gynodiversity 摄影图库 · 躺式 / 站立 / 前厅三大类，可选投稿者必须同时拥有的大类",
        )
        self.header = header
        self.open_site_btn = text_button("原站", "external", cls="ghost")
        self.open_site_btn.setToolTip("在浏览器中打开当前筛选的 Gynodiversity 图库")
        self.open_site_btn.clicked.connect(self._open_source)
        self.verify_btn = text_button("站点验证", "shield", cls="soft")
        self.verify_btn.setToolTip("打开内置浏览器完成站点人机验证并保存 Cookie")
        self.verify_btn.clicked.connect(self._manual_verify)
        self.refresh_btn = text_button("刷新", "refresh", cls="soft")
        self.refresh_btn.clicked.connect(lambda: self._reload_page(self._page))
        header.add_widget(self.open_site_btn)
        header.add_widget(self.verify_btn)
        header.add_widget(self.refresh_btn)
        self.layout_.addWidget(header)

        filters = QFrame()
        filters.setProperty("card", "soft")
        self.filter_card = filters
        fl = QVBoxLayout(filters)
        fl.setContentsMargins(16, 14, 16, 16)
        fl.setSpacing(12)

        view_row = QHBoxLayout()
        view_row.setContentsMargins(0, 0, 0, 0)
        view_row.setSpacing(8)
        self._view_group = QButtonGroup(self)
        self._view_group.setExclusive(True)
        self.view_buttons: dict[str, QPushButton] = {}
        for code in VIEW_CODES:
            button = self._view_button(VIEW_LABELS_CN[code], code)
            button.clicked.connect(
                lambda _checked=False, c=code: self._on_view_clicked(c)
            )
            self._view_group.addButton(button)
            self.view_buttons[code] = button
            view_row.addWidget(button)
        view_row.addWidget(
            label("选择主要大类；也可要求投稿者必须同时拥有其他大类", "dim")
        )
        view_row.addStretch(1)
        fl.addLayout(view_row)

        self.require_group = QGroupBox("投稿者必须拥有")
        self.require_group.setStyleSheet(
            "QGroupBox { border: 1px solid #F0E2D8;"
            " border-radius: 10px; margin-top: 13px;"
            " padding: 13px 10px 8px 10px; color: #8C6B5A; }"
            "QGroupBox::title { subcontrol-origin: margin; left: 10px;"
            " padding: 0 6px; color: #8C6B5A; }"
        )
        require_layout = QHBoxLayout(self.require_group)
        require_layout.setContentsMargins(10, 4, 10, 8)
        require_layout.setSpacing(26)
        self.require_checks: dict[str, QCheckBox] = {}
        for code in VIEW_CODES:
            check = QCheckBox(VIEW_LABELS_CN[code])
            check.toggled.connect(lambda _checked=False: self._on_require_toggled())
            self.require_checks[code] = check
            require_layout.addWidget(check)
        require_layout.addStretch(1)
        fl.addWidget(self.require_group)

        options = QHBoxLayout()
        options.setContentsMargins(0, 0, 0, 0)
        options.setSpacing(9)
        options.addWidget(label("排序方式", "dim"))
        self.sort_combo = QComboBox()
        for text, value in SORT_LABELS:
            self.sort_combo.addItem(text, value)
        self.sort_combo.setFixedWidth(128)
        self.sort_combo.currentIndexChanged.connect(lambda _i: self._on_sort_changed())
        options.addWidget(self.sort_combo)
        self.shuffle_btn = text_button("换一批", "refresh", cls="soft", icon_size=14)
        self.shuffle_btn.setToolTip("重新随机抽取一批照片")
        self.shuffle_btn.clicked.connect(self._on_shuffle)
        self.shuffle_btn.hide()
        options.addWidget(self.shuffle_btn)
        options.addWidget(label(f"{GRID_ROWS} 行 × {GRID_COLUMNS} 列 · 每页 {GRID_PAGE_SIZE} 张", "dim"))
        options.addStretch(1)
        fl.addLayout(options)
        self.layout_.addWidget(filters)

        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(8)
        self.status_spinner = Spinner(18)
        self.status_spinner.hide()
        status_row.addWidget(self.status_spinner)
        self.status_label = label("准备加载…", "muted")
        status_row.addWidget(self.status_label, 1)
        self.layout_.addLayout(status_row)

        self.banner = QFrame()
        self.banner.setProperty("card", "soft")
        banner_layout = QHBoxLayout(self.banner)
        banner_layout.setContentsMargins(12, 8, 12, 8)
        banner_layout.setSpacing(10)
        self.banner_label = label("", "muted", wrap=True)
        banner_layout.addWidget(self.banner_label, 1)
        self.banner_verify = text_button("打开验证", "shield", cls="soft")
        self.banner_verify.clicked.connect(self._manual_verify)
        self.banner_verify.hide()
        banner_layout.addWidget(self.banner_verify)
        self.banner_retry = text_button("重试", "refresh", cls="soft")
        self.banner_retry.clicked.connect(lambda: self._reload_page(self._page))
        banner_layout.addWidget(self.banner_retry)
        self.banner.hide()
        self.layout_.addWidget(self.banner)

        self.grid_container = QWidget()
        self.grid_container.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)
        self.grid_flow = GridColumnsLayout(
            self.grid_container,
            columns=GRID_COLUMNS,
            margin=0,
            h_spacing=10,
            v_spacing=10,
            min_cell_width=90,
        )
        self.layout_.addWidget(self.grid_container)

        self.empty_label = label("", "muted")
        self.empty_label.setAlignment(Qt.AlignCenter)
        self.empty_label.setMinimumHeight(140)
        self.empty_label.hide()
        self.layout_.addWidget(self.empty_label)

        self.pagination = QWidget()
        pagination_layout = QHBoxLayout(self.pagination)
        pagination_layout.setContentsMargins(0, 0, 0, 0)
        pagination_layout.setSpacing(8)
        self.prev_page_btn = text_button("上一页", "back", cls="ghost")
        self.prev_page_btn.clicked.connect(lambda: self._step_page(-1))
        self.next_page_btn = text_button("下一页", "chevron_right", cls="ghost")
        self.next_page_btn.clicked.connect(lambda: self._step_page(1))
        self.page_spin = QSpinBox()
        self.page_spin.setRange(1, 1)
        self.page_spin.setValue(1)
        self.page_spin.setFixedWidth(72)
        self.page_spin.setAlignment(Qt.AlignCenter)
        self.page_spin.setKeyboardTracking(False)
        self.page_spin.editingFinished.connect(self._jump_to_spin_page)
        self.page_total_label = label("", "dim")
        self.page_go_btn = text_button("跳转", None, cls="ghost")
        self.page_go_btn.clicked.connect(self._jump_to_spin_page)
        pagination_layout.addStretch(1)
        pagination_layout.addWidget(self.prev_page_btn)
        pagination_layout.addWidget(label("第", "dim"))
        pagination_layout.addWidget(self.page_spin)
        pagination_layout.addWidget(self.page_total_label)
        pagination_layout.addWidget(self.page_go_btn)
        pagination_layout.addWidget(self.next_page_btn)
        pagination_layout.addStretch(1)
        self.pagination.hide()
        self.layout_.addWidget(self.pagination)

        self.layout_.addStretch(1)
        self.scroll.setWidget(content)
        outer.addWidget(self.scroll)

    @staticmethod
    def _view_button(text: str, code: str) -> QPushButton:
        button = QPushButton(text)
        button.setCheckable(True)
        button.setCursor(Qt.PointingHandCursor)
        button.setMinimumSize(118, 46)
        button.setToolTip(
            {
                "VA": "Recumbent · 躺式",
                "VF": "Standing · 站立",
                "VP": "Vestibule · 前厅",
            }.get(code, text)
        )
        button.setStyleSheet(
            "QPushButton { background: #FFFFFF; color: #3A261D;"
            " border: 1px solid #F0E2D8; border-radius: 10px;"
            " padding: 0 24px; font-size: 14px; font-weight: 700; }"
            "QPushButton:hover { background: #FFF3EA;"
            " border-color: #E8843C; }"
            "QPushButton:checked { background: #E8843C; color: #FFFFFF;"
            " border-color: #E8843C; }"
        )
        return button

    # ------------------------------------------------------------------
    def _load_state(self) -> None:
        settings = self.ctx.settings
        view = str(settings.get("diversity_view", "VA") or "VA").upper()
        if view not in VIEW_CODES:
            view = "VA"
        raw_requires = settings.get("diversity_requires", []) or []
        if isinstance(raw_requires, str):
            raw_requires = raw_requires.split(",")
        requires = set()
        for value in raw_requires if isinstance(raw_requires, (list, tuple, set)) else []:
            code = str(value or "").strip().upper()
            if code in VIEW_CODES and code != view:
                requires.add(code)
        sort = str(settings.get("diversity_sort", "newest") or "newest").lower()
        if sort not in VIEW_SORTS:
            sort = "newest"
        self._view = view
        self._requires = requires
        self._sort = sort
        self._size = GRID_PAGE_SIZE
        self._seed = random.getrandbits(32) if sort == "random" else 0

        self._syncing = True
        try:
            self.view_buttons[view].setChecked(True)
            self._update_require_checks()
            self._set_combo(self.sort_combo, sort)
        finally:
            self._syncing = False
        self.shuffle_btn.setVisible(sort == "random")

    @staticmethod
    def _set_combo(combo: QComboBox, value) -> None:
        index = combo.findData(value)
        combo.setCurrentIndex(max(0, index))

    def _update_require_checks(self) -> None:
        for code, check in self.require_checks.items():
            is_main = code == self._view
            check.blockSignals(True)
            try:
                check.setVisible(not is_main)
                check.setChecked((not is_main) and code in self._requires)
            finally:
                check.blockSignals(False)

    def _save_state(self) -> None:
        try:
            self.ctx.settings.update(
                {
                    "diversity_view": self._view,
                    "diversity_requires": sorted(
                        self._requires, key=lambda item: VIEW_ORDER.get(item, 99)
                    ),
                    "diversity_sort": self._sort,
                }
            )
        except Exception:
            log.debug("could not save diversity state", exc_info=True)

    # ------------------------------------------------------------------
    def on_show(self) -> None:
        if not self._initialized:
            self._initialized = True
            self._reload_page(self._page)
        self._relayout_tiles()

    def _current_query(self, page: int) -> SearchQuery:
        requires = tuple(
            sorted(self._requires, key=lambda item: VIEW_ORDER.get(item, 99))
        )
        return SearchQuery(
            tags="",
            page=max(1, int(page)),
            rating="all",
            sort=self._sort,
            period="",
            view=self._view,
            requires=requires,
            size=self._size,
            seed=self._seed,
        )

    def _reload_page(self, page: int) -> None:
        page = max(1, int(page or 1))
        if self._sort == "random":
            page = 1
        self._loading = True
        self._token += 1
        token = self._token
        self._page = page
        self._clear_tiles()
        self.empty_label.hide()
        self.banner.hide()
        self.banner_verify.hide()
        self.pagination.hide()
        self.status_spinner.start()
        self.status_spinner.show()
        self.status_label.setText("正在加载照片…")
        query = self._current_query(page)
        run_async(
            self._fetch_page,
            query,
            on_result=lambda result: self._on_page_result(token, result),
            on_error=lambda message: self._on_page_failed(token, message),
            pool=self.gallery.pool,
        )

    def _fetch_page(self, query: SearchQuery) -> FetchResult:
        try:
            page = self.gallery.fetch(SITE_ID, "search", query)
            return FetchResult(page=page)
        except SiteChallengeError as exc:
            return FetchResult(
                error=str(exc), challenge=True, url=str(getattr(exc, "url", "") or "")
            )
        except CapabilityUnavailable as exc:
            return FetchResult(error=str(exc), capability=True)
        except GalleryError as exc:
            return FetchResult(error=str(exc))
        except Exception as exc:
            log.debug("diversity request failed", exc_info=True)
            return FetchResult(error=f"加载失败：{exc}")

    def _on_page_result(self, token: int, result: FetchResult) -> None:
        if token != self._token:
            return
        self._loading = False
        self.status_spinner.stop()
        self.status_spinner.hide()
        if not result.ok or result.page is None:
            self._handle_load_error(result)
            return
        page = result.page
        self._posts = list(page.posts)
        self._page = max(1, int(page.page or self._page))
        self._total = max(0, int(page.total or 0))
        self._contributors = max(0, int(getattr(page, "contributors", 0) or 0))
        self._page_count = max(
            1, math.ceil(self._total / max(1, self._size)) if self._total else 1
        )
        self.banner.hide()
        self.banner_verify.hide()
        self._populate_tiles(self._posts)
        self._update_status(self._posts)
        self._update_pagination()
        if self._posts:
            self.empty_label.hide()
            self.grid_container.show()
        else:
            self.grid_container.hide()
            self.empty_label.setText(
                "没有符合这些条件的投稿者照片。"
                if self._requires
                else "该类别暂无照片。"
            )
            self.empty_label.show()

    def _on_page_failed(self, token: int, message: str) -> None:
        if token != self._token:
            return
        self._loading = False
        self.status_spinner.stop()
        self.status_spinner.hide()
        self._handle_load_error(FetchResult(error=message or "加载失败"))

    def _handle_load_error(self, result: FetchResult) -> None:
        self.grid_container.hide()
        self._posts = []
        self._tiles.clear()
        if result.challenge:
            self._last_challenge_url = result.url or ACCESS_URL
            self.banner_label.setText(
                "Gynodiversity 需要通过 /gallery-access 内容确认与 Turnstile 人机验证。"
                "内置浏览器会自动勾选并尝试提交；通过后保存访问 Cookie 并自动重试。"
            )
            self.banner_verify.show()
            self.banner.show()
            self.status_label.setText("需要站点验证")
            self.empty_label.setText("请先完成站点验证，然后重试。")
            self.empty_label.show()
            self._maybe_auto_verify()
            return
        self.banner_label.setText(result.error or "照片加载失败，请稍后重试")
        self.banner_verify.hide()
        self.banner.show()
        self.status_label.setText("加载失败")
        self.empty_label.setText("照片暂时无法加载，请稍后重试。")
        self.empty_label.show()

    def _maybe_auto_verify(self) -> None:
        if not self.isVisible():
            return
        if not bool(self.ctx.settings.get("gallery_auto_verify", True)):
            return
        if self._verifying or SITE_ID in self._auto_verified:
            return
        self._auto_verified.add(SITE_ID)
        QTimer.singleShot(350, self._open_verification)

    def _manual_verify(self) -> None:
        self._open_verification()

    def _open_verification(self) -> None:
        if self._verifying:
            return
        # The site gates the whole gallery behind /gallery-access (agreement
        # checkbox + Cloudflare Turnstile), which issues __Host-gd_until.
        start_url = (
            str(getattr(self.adapter, "verification_url", "") or "")
            or ACCESS_URL
        )
        self._verifying = True
        try:
            accepted = self.gallery.open_verification(SITE_ID, self, start_url)
        except Exception as exc:
            self._verifying = False
            self.ctx.toast(f"打开验证窗口失败：{exc}", "error", 3500)
            return
        finally:
            self._verifying = False
        if accepted:
            self._auto_verified.add(SITE_ID)
            self._last_challenge_url = ""
            self.ctx.toast("验证 Cookie 已保存，正在重新加载…", "info", 3000)
            self._reload_page(self._page)

    # ------------------------------------------------------------------
    def _populate_tiles(self, posts: list) -> None:
        self._clear_tiles()
        adapter = self.adapter
        referer = getattr(adapter, "referer", f"{BASE}/gallery")
        for post in posts:
            tile = DiversityTile(
                post,
                self.gallery.thumbs,
                referer=referer,
                parent=self.grid_container,
            )
            tile.clicked.connect(self._open_viewer)
            self.grid_flow.addWidget(tile)
            self._tiles.append(tile)
        self._relayout_tiles()

    def _clear_tiles(self) -> None:
        while self.grid_flow.count():
            item = self.grid_flow.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self._tiles.clear()
        self.grid_container.updateGeometry()

    def _relayout_tiles(self) -> None:
        if not self._tiles:
            return
        # The fixed 6-column grid sizes every square tile to the exact column
        # width; callers only need to invalidate geometry.
        self.grid_flow.invalidate()
        self.grid_container.updateGeometry()

    def _update_status(self, posts: list) -> None:
        total = self._total
        contributors = self._contributors
        if self._sort == "random":
            text = f"随机展示 {len(posts):,} 张"
            if total:
                text += f" · 共 {total:,} 张照片"
            if contributors:
                text += f"，来自 {contributors:,} 位投稿者"
            self.status_label.setText(text)
            return
        if posts:
            offset = (max(1, self._page) - 1) * self._size
            start = offset + 1
            end = offset + len(posts)
            if contributors:
                text = (
                    f"来自 {contributors:,} 位投稿者的 {total:,} 张照片中的"
                    f"第 {start:,}-{end:,} 张"
                )
            else:
                text = f"{total:,} 张照片中的第 {start:,}-{end:,} 张"
            self.status_label.setText(text)
        else:
            self.status_label.setText(
                "没有符合这些条件的投稿者照片。"
                if self._requires
                else "该类别暂无照片。"
            )

    def _update_pagination(self) -> None:
        pages = self._page_count
        if self._sort != "random" and pages > 1:
            self.pagination.show()
            self.prev_page_btn.setEnabled(self._page > 1)
            self.next_page_btn.setEnabled(self._page < pages)
            self.page_spin.blockSignals(True)
            self.page_spin.setRange(1, pages)
            self.page_spin.setValue(min(max(1, self._page), pages))
            self.page_spin.blockSignals(False)
            self.page_total_label.setText(f"页 / 共 {pages:,} 页")
        else:
            self.pagination.hide()

    # ------------------------------------------------------------------
    def _on_view_clicked(self, code: str) -> None:
        if self._syncing or code not in VIEW_CODES:
            return
        if code == self._view:
            return
        self._view = code
        self._requires.discard(code)
        self._update_require_checks()
        self._save_state()
        self._reload_page(1)

    def _on_require_toggled(self) -> None:
        if self._syncing:
            return
        self._requires = {
            code
            for code, check in self.require_checks.items()
            if code != self._view and check.isChecked()
        }
        self._save_state()
        self._reload_page(1)

    def _on_sort_changed(self) -> None:
        if self._syncing:
            return
        sort = str(self.sort_combo.currentData() or "newest")
        if sort not in VIEW_SORTS:
            sort = "newest"
        self._sort = sort
        if sort == "random":
            self._seed = random.getrandbits(32)
        else:
            self._seed = 0
        self.shuffle_btn.setVisible(sort == "random")
        self._save_state()
        self._reload_page(1)

    def _on_shuffle(self) -> None:
        if self._sort != "random" or self._loading:
            return
        self._seed = random.getrandbits(32)
        self._reload_page(1)

    def _step_page(self, delta: int) -> None:
        if self._loading:
            return
        target = self._page + delta
        if 1 <= target <= self._page_count:
            self._reload_page(target)

    def _jump_to_spin_page(self) -> None:
        if self._sort == "random" or self._loading:
            return
        target = max(1, min(self.page_spin.value(), self._page_count))
        if target != self._page:
            self._reload_page(target)

    def _open_source(self) -> None:
        query = urlencode(
            {
                "view": self._view,
                "sort": self._sort,
                "size": self._size,
                "page": self._page,
                **(
                    {
                        "requires": ",".join(
                            sorted(
                                self._requires,
                                key=lambda item: VIEW_ORDER.get(item, 99),
                            )
                        )
                    }
                    if self._requires
                    else {}
                ),
            }
        )
        QDesktopServices.openUrl(QUrl(f"{GALLERY_URL}?{query}"))

    def _open_viewer(self, post) -> None:
        index = next(
            (i for i, item in enumerate(self._posts) if item.key == post.key),
            0,
        )
        dialog = DiversityViewerDialog(self.ctx, self._posts, index, self)
        previous = self._viewer
        self._viewer = dialog
        if previous is not None:
            try:
                previous.deleteLater()
            except RuntimeError:
                pass
        dialog.exec()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        QTimer.singleShot(0, self._relayout_tiles)

    def eventFilter(self, obj, event) -> bool:
        scroll = getattr(self, "scroll", None)
        if scroll is not None and obj is scroll.viewport():
            if event.type() == QEvent.Resize:
                QTimer.singleShot(0, self._relayout_tiles)
        return super().eventFilter(obj, event)
