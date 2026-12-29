"""PrismPic main window: compact sidebar, global search and page router."""
from __future__ import annotations

import logging
import time

from PySide6.QtCore import QSize, Qt, QThreadPool, QTimer, QUrl
from PySide6.QtGui import QCloseEvent, QDesktopServices, QGuiApplication, QIcon, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QMainWindow, QPushButton, QStackedWidget, QVBoxLayout, QWidget,
)

from .config import APP_DISPLAY_NAME, APP_NAME, APP_VERSION, UPDATE_REPO
from .context import AppContext
from .pages.cosplay import CosplayPage
from .download import DownloadManager
from .gallery.service import GalleryService
from .local_favorites import LocalFavoritesStore
from .models import UserProfile
from .net.proxy import ProxyConfig, apply_qt_proxy
from .pages.detail import DetailPage
from .pages.diversity import DiversityPage
from .pages.downloads import DownloadsPage
from .pages.favorites import FavoritesPage
from .pages.gallery import GalleryPage
from .pages.home import HomePage
from .pages.reading import ReadingPage
from .pages.search import SearchPage
from .pages.settings import SettingsPage
from .reading_history import ReadingHistoryStore
from .service import JMService, parse_jm_id
from .settings import Settings
from .theme import ACCENT, apply_dark_titlebar, icon
from .updater import (
    UpdateStatus,
    fetch_latest_release,
    is_skipped,
    mark_checked,
    should_auto_check,
    skip_release,
)
from .widgets.base import Avatar, ClickableFrame, NavButton, ToastManager, icon_button, label
from .widgets.dialogs import ConfirmDialog
from .widgets.update_dialog import UpdateDialog
from .workers import run_async

log = logging.getLogger(__name__)

NAV_ITEMS = [
    ("home", "首页", "home"),
    ("gallery", "图库", "grid"),
    ("diversity", "多样性", "sparkles"),
    ("cosplay", "Cosplay", "user"),
    ("favorites", "收藏夹", "heart"),
    ("downloads", "下载", "download"),
    ("reading", "阅读", "book"),
    ("settings", "设置", "settings"),
]


class MainWindow(QMainWindow):
    def __init__(self, service: JMService, settings: Settings) -> None:
        super().__init__()
        self.service = service
        self.settings = settings
        self.downloads = DownloadManager(service, settings, self)
        self.history = ReadingHistoryStore()
        self.local_favorites = LocalFavoritesStore()
        self.gallery = GalleryService(settings)
        self.proxy_resolver = self.gallery.proxy
        self.ctx = AppContext(
            service, settings, self.downloads, self.history, self,
            proxy=self.proxy_resolver, gallery=self.gallery,
            local_favorites=self.local_favorites,
        )
        self._toast_manager: ToastManager | None = None
        self._nav_buttons: dict[str, NavButton] = {}
        self._pages: dict[str, QWidget] = {}
        self._current_key = "home"
        self._search_mode = "home"
        self._search_texts: dict[str, str] = {}
        self._reader_fullscreen = False
        self._reader_sidebar_visible = True
        self._reader_topbar_visible = True
        self._sidebar_visible = True
        self._was_maximized = False
        self._checkin_busy = False
        self._domain_busy = False
        self._update_check_busy = False
        self._history_sync_busy = False
        self._favorites_sync_busy = False
        self._build()
        self._restore_window()
        self.downloads.notice.connect(self.toast)
        self._update_user_ui()

        self._proxy_generation = self.proxy_resolver.generation
        self._proxy_timer = QTimer(self)
        self._proxy_timer.setInterval(1500)
        self._proxy_timer.timeout.connect(self._poll_proxy)
        self._proxy_timer.start()
        QTimer.singleShot(0, lambda: self.navigate("home"))
        QTimer.singleShot(500, self._apply_light_titlebar)
        QTimer.singleShot(1500, self._auto_startup_tasks)

    # ------------------------------------------------------------------
    def _build(self) -> None:
        self.setWindowTitle(f"{APP_DISPLAY_NAME} · {APP_NAME}  v{APP_VERSION}")
        self.setWindowIcon(QIcon(":/assets/icon.png"))
        # Never allow the window to shrink below a quarter of the screen area
        # (half the screen width and half the screen height).
        screen = QGuiApplication.primaryScreen()
        if screen:
            geometry = screen.geometry()
            self.setMinimumSize(
                max(1, (geometry.width() + 1) // 2),
                max(1, (geometry.height() + 1) // 2),
            )
        else:
            self.setMinimumSize(960, 540)
        self._toast_manager = ToastManager(self)

        root = QWidget()
        root.setObjectName("Root")
        self._root = root
        self.setCentralWidget(root)
        layout = QHBoxLayout(root)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.sidebar = self._build_sidebar()
        layout.addWidget(self.sidebar)

        right = QWidget()
        right.setObjectName("Transparent")
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(0)
        self.topbar = self._build_topbar()
        right_layout.addWidget(self.topbar)
        self.stack = QStackedWidget()
        self.stack.setObjectName("PageStack")
        right_layout.addWidget(self.stack, 1)
        layout.addWidget(right, 1)

        self.home_page = HomePage(self.ctx)
        self.search_page = SearchPage(self.ctx)
        self.gallery_page = GalleryPage(self.ctx)
        self.diversity_page = DiversityPage(self.ctx)
        self.cosplay_page = CosplayPage(self.ctx)
        self.detail_page = DetailPage(self.ctx)
        self.favorites_page = FavoritesPage(self.ctx)
        self.downloads_page = DownloadsPage(self.ctx)
        self.reading_page = ReadingPage(self.ctx)
        self.settings_page = SettingsPage(self.ctx)
        for key, page in (
            ("home", self.home_page),
            ("search", self.search_page),
            ("gallery", self.gallery_page),
            ("diversity", self.diversity_page),
            ("cosplay", self.cosplay_page),
            ("detail", self.detail_page),
            ("favorites", self.favorites_page),
            ("downloads", self.downloads_page),
            ("reading", self.reading_page),
            ("settings", self.settings_page),
        ):
            self._pages[key] = page
            self.stack.addWidget(page)

        self._shortcuts = []
        for sequence, callback in (
            ("Ctrl+K", self.focus_search),
            ("Ctrl+F", self.focus_search),
            ("Ctrl+B", self.toggle_sidebar),
            ("Escape", self._escape),
        ):
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.activated.connect(callback)
            self._shortcuts.append(shortcut)
        for index, (key, _, _) in enumerate(NAV_ITEMS, start=1):
            shortcut = QShortcut(QKeySequence(f"Ctrl+{index}"), self)
            shortcut.activated.connect(lambda k=key: self.navigate(k))
            self._shortcuts.append(shortcut)

        self.sidebar_recall = icon_button(
            "chevron_right", "显示侧边栏（Ctrl+B）", size=14, button_size=26, cls="soft"
        )
        self.sidebar_recall.setParent(root)
        self.sidebar_recall.setFixedSize(26, 86)
        self.sidebar_recall.clicked.connect(self.toggle_sidebar)
        self.sidebar_recall.hide()

    def _build_sidebar(self) -> QWidget:
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(210)
        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(14, 18, 14, 14)
        layout.setSpacing(5)

        logo_row = QHBoxLayout()
        logo_row.setSpacing(11)
        logo = QLabel()
        logo.setFixedSize(40, 40)
        pixmap = QPixmap(":/assets/icon.png")
        if not pixmap.isNull():
            logo.setPixmap(pixmap.scaled(40, 40, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        logo_row.addWidget(logo)
        col = QVBoxLayout()
        col.setSpacing(0)
        title = label(APP_DISPLAY_NAME, "h3")
        title.setStyleSheet("font-size: 16px; font-weight: 800;")
        sub = label(APP_NAME, "dim")
        sub.setStyleSheet("font-size: 9px; letter-spacing: 1.2px; color: #A28571;")
        col.addWidget(title)
        col.addWidget(sub)
        logo_row.addLayout(col, 1)
        layout.addLayout(logo_row)
        layout.addSpacing(22)
        layout.addWidget(label("导航", "dim"))
        layout.addSpacing(4)

        self._nav_group = QButtonGroup(self)
        self._nav_group.setExclusive(True)
        for key, text, icon_name in NAV_ITEMS:
            button = NavButton(text, icon_name, sidebar)
            button.clicked.connect(lambda _checked=False, k=key: self.navigate(k))
            self._nav_group.addButton(button)
            self._nav_buttons[key] = button
            layout.addWidget(button)
        layout.addStretch(1)

        storage = QFrame()
        storage.setProperty("card", "soft")
        sl = QVBoxLayout(storage)
        sl.setContentsMargins(11, 10, 11, 10)
        sl.setSpacing(5)
        top = QHBoxLayout()
        top.setSpacing(6)
        top.addWidget(label("下载目录", "dim"))
        top.addStretch(1)
        open_btn = icon_button("folder", "打开下载目录", size=14, button_size=26)
        open_btn.clicked.connect(self._open_download_dir)
        top.addWidget(open_btn)
        sl.addLayout(top)
        self.storage_label = label("", "muted")
        self.storage_label.setStyleSheet("font-size: 11px;")
        sl.addWidget(self.storage_label)
        layout.addWidget(storage)
        layout.addSpacing(8)

        self.user_card = ClickableFrame()
        self.user_card.setObjectName("SidebarUser")
        ul = QHBoxLayout(self.user_card)
        ul.setContentsMargins(10, 9, 10, 9)
        ul.setSpacing(9)
        self.sidebar_avatar = Avatar("P", 36)
        ul.addWidget(self.sidebar_avatar)
        ucol = QVBoxLayout()
        ucol.setSpacing(0)
        self.sidebar_user_name = label("未登录", "h3")
        self.sidebar_user_name.setStyleSheet("font-size: 12px;")
        self.sidebar_user_meta = label("点击登录", "dim")
        ucol.addWidget(self.sidebar_user_name)
        ucol.addWidget(self.sidebar_user_meta)
        ul.addLayout(ucol, 1)
        chevron = QLabel()
        chevron.setPixmap(icon("chevron_right", "#A28571", 14).pixmap(14, 14))
        ul.addWidget(chevron)
        self.user_card.clicked.connect(self._on_user_clicked)
        layout.addWidget(self.user_card)
        self.version_button = QPushButton(f"v{APP_VERSION}  ·  PrismPic")
        self.version_button.setObjectName("VersionCheckButton")
        self.version_button.setCursor(Qt.PointingHandCursor)
        self.version_button.setFlat(True)
        self.version_button.setToolTip("点击检查更新")
        self.version_button.setStyleSheet(
            "color: #A28571; font-size: 10px; border: none; background: transparent; padding: 4px;"
        )
        self.version_button.clicked.connect(lambda: self.run_update_check(manual=True))
        layout.addWidget(self.version_button, 0, Qt.AlignCenter)
        return sidebar

    def _build_topbar(self) -> QWidget:
        bar = QFrame()
        bar.setObjectName("TopBar")
        bar.setFixedHeight(64)
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(20, 0, 20, 0)
        layout.setSpacing(10)

        self.sidebar_toggle_btn = icon_button(
            "list", "隐藏侧边栏（Ctrl+B）", size=16, button_size=34, cls="ghost"
        )
        self.sidebar_toggle_btn.clicked.connect(self.toggle_sidebar)
        layout.addWidget(self.sidebar_toggle_btn)

        self.search_edit = QLineEdit()
        self.search_edit.setObjectName("SearchInput")
        self.search_edit.setPlaceholderText("搜索作品名、作者、标签或 JM 编号…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setMinimumHeight(38)
        self.search_edit.setMaximumWidth(660)
        action = self.search_edit.addAction(
            icon("search", "#8C6B5A", 17), QLineEdit.LeadingPosition
        )
        action.triggered.connect(self.focus_search)
        self.search_edit.returnPressed.connect(self._on_search_enter)
        layout.addWidget(self.search_edit, 1)
        self.search_hint = label("Enter 搜索 · Ctrl+K 聚焦", "dim")
        layout.addWidget(self.search_hint)
        layout.addStretch(1)
        self._search_texts = {"home": "", "gallery": "", "cosplay": ""}

        self.top_status = QLabel("JM 漫画")
        self.top_status.setStyleSheet(
            f"background: {ACCENT}22; border: 1px solid {ACCENT}33;"
            f"color: #CC7435; border-radius: 9px; padding: 4px 10px; font-size: 10px;"
        )
        self.top_status.setFixedHeight(26)
        self.top_status.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.top_status, 0, Qt.AlignVCenter)

        self.account_btn = QPushButton("登录")
        self.account_btn.setProperty("class", "soft")
        self.account_btn.setIcon(icon("user", "#CC7435", 16))
        self.account_btn.setIconSize(QSize(16, 16))
        self.account_btn.setMinimumHeight(34)
        self.account_btn.setMinimumWidth(96)
        self.account_btn.setCursor(Qt.PointingHandCursor)
        self.account_btn.clicked.connect(self._on_account_clicked)
        layout.addWidget(self.account_btn)

        settings_btn = icon_button("settings", "设置", size=17, button_size=34, cls="ghost")
        settings_btn.clicked.connect(lambda: self.navigate("settings"))
        layout.addWidget(settings_btn)
        return bar

    # ------------------------------------------------------------------
    def is_sidebar_visible(self) -> bool:
        return bool(self._sidebar_visible)

    def set_sidebar_visible(self, visible: bool) -> None:
        visible = bool(visible)
        self._sidebar_visible = visible
        if not visible:
            self.sidebar.hide()
        elif not self._reader_fullscreen:
            self.sidebar.show()
        self._update_sidebar_affordances()

    def toggle_sidebar(self) -> None:
        if getattr(self, "gallery_page", None) is not None:
            if self.gallery_page.is_immersive():
                self.gallery_page.set_immersive(False)
                self.set_sidebar_visible(True)
                return
        self.set_sidebar_visible(not self._sidebar_visible)

    def _leave_gallery_immersive(self) -> None:
        if getattr(self, "gallery_page", None) is not None:
            if self.gallery_page.is_immersive():
                self.gallery_page.set_immersive(False)

    def _update_sidebar_affordances(self) -> None:
        visible = bool(getattr(self, "_sidebar_visible", True))
        if hasattr(self, "sidebar_toggle_btn"):
            self.sidebar_toggle_btn.setIcon(
                icon("list" if visible else "chevron_right", "#8C6B5A", 16)
            )
            self.sidebar_toggle_btn.setToolTip(
                "隐藏侧边栏（Ctrl+B）" if visible else "显示侧边栏（Ctrl+B）"
            )
        immersive = bool(getattr(self, "gallery_page", None) is not None and self.gallery_page.is_immersive())
        show = not visible and not self._reader_fullscreen and not immersive
        self.sidebar_recall.setVisible(show)
        if show:
            self._position_sidebar_recall()
            self.sidebar_recall.raise_()

    def _position_sidebar_recall(self) -> None:
        if not hasattr(self, "sidebar_recall") or not hasattr(self, "_root"):
            return
        height = max(0, self._root.height())
        self.sidebar_recall.move(4, max(10, (height - self.sidebar_recall.height()) // 2))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._position_sidebar_recall()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._position_sidebar_recall()

    def set_reader_fullscreen(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if enabled == self._reader_fullscreen:
            return
        if enabled:
            self._reader_sidebar_visible = self._sidebar_visible
            self._reader_topbar_visible = self.topbar.isVisible()
            self._was_maximized = self.isMaximized()
            self._reader_fullscreen = True
            self.sidebar.hide()
            self.topbar.hide()
            self.sidebar_recall.hide()
            self.showFullScreen()
        else:
            self._reader_fullscreen = False
            page = self.stack.currentWidget()
            callback = getattr(page, "on_fullscreen_cancelled", None)
            if callable(callback):
                callback()
            self.showNormal()
            if self._reader_topbar_visible:
                self.topbar.show()
            else:
                self.topbar.hide()
            self.set_sidebar_visible(self._reader_sidebar_visible)
            if self._was_maximized:
                self.showMaximized()
            self._apply_light_titlebar()

    def navigate(self, key: str) -> None:
        if self._reader_fullscreen:
            self.set_reader_fullscreen(False)
        if key != "gallery":
            self._leave_gallery_immersive()
        page = self._pages.get(key)
        if page is None:
            return
        self.stack.setCurrentWidget(page)
        self._current_key = key
        self.set_search_mode(key if key in ("gallery", "cosplay") else "home")
        button = self._nav_buttons.get(key)
        if button:
            button.setChecked(True)
        elif key == "detail":
            self._nav_buttons["home"].setChecked(True)
        on_show = getattr(page, "on_show", None)
        if callable(on_show):
            on_show()
        self._update_storage_card()
        self._apply_light_titlebar()

    def perform_search(
        self, query: str, force_search_page: bool = False,
        search_type: int | None = None, reset_filters: bool = False,
    ) -> None:
        query = (query or "").strip()
        if not query:
            self.focus_search()
            return
        self.search_edit.setText(query)
        album_id = parse_jm_id(query)
        if album_id and not force_search_page:
            self.show_detail(album_id, from_page="home")
            return
        self.navigate("search")
        self.search_page.search(query, search_type=search_type, reset_filters=reset_filters)

    def show_detail(self, album_id: str, from_page: str | None = None) -> None:
        self._leave_gallery_immersive()
        source = from_page or (
            self._current_key if self._current_key in ("home", "search", "favorites") else "home"
        )
        self.stack.setCurrentWidget(self.detail_page)
        self._current_key = "detail"
        self.set_search_mode("home")
        self._nav_buttons["home"].setChecked(True)
        self.detail_page.load(str(album_id), from_page=source)
        self._update_storage_card()

    def open_reading_history(self, entry) -> None:
        self._leave_gallery_immersive()
        self.stack.setCurrentWidget(self.detail_page)
        self._current_key = "detail"
        self.set_search_mode("home")
        self._nav_buttons["home"].setChecked(True)
        self.detail_page.open_online_history(entry)
        self._update_storage_card()
        self._apply_light_titlebar()

    def show_category(self, category_id: str, category_name: str = "") -> None:
        """Category shortcuts resolve to the home top filter."""
        self._leave_gallery_immersive()
        self.set_search_mode("home")
        self.navigate("home")
        self.home_page.select_category(category_id)

    def set_search_mode(self, mode: str) -> None:
        mode = str(mode or "home")
        if mode not in ("home", "gallery", "cosplay"):
            mode = "home"
        if mode == self._search_mode:
            return
        # Keep the shared top search bar at the exact same position for every
        # mode; preserve each mode's own search text when switching.
        self._search_texts[self._search_mode] = self.search_edit.text()
        self.search_edit.setText(self._search_texts.get(mode, ""))
        if mode == "gallery":
            self.search_edit.setPlaceholderText("输入标签，空格分隔；-tag 排除；Enter 搜索")
            self.search_hint.setText("Enter 搜索 · 空格分隔标签 · -tag 排除")
        elif mode == "cosplay":
            self.search_edit.setPlaceholderText("搜索 Cosplay 作品名称或标签…")
            self.search_hint.setText("Enter 搜索 · Cosplaytele")
        else:
            self.search_edit.setPlaceholderText("搜索作品名、作者、标签或 JM 编号…")
            self.search_hint.setText("Enter 搜索 · Ctrl+K 聚焦")
        self._search_mode = mode
        self.top_status.setVisible(mode == "home")

    def set_gallery_mode(self, enabled: bool) -> None:
        self.set_search_mode("gallery" if enabled else "home")

    def set_cosplay_mode(self, enabled: bool) -> None:
        self.set_search_mode("cosplay" if enabled else "home")

    def _on_search_enter(self) -> None:
        if self._search_mode == "gallery":
            self.gallery_page.start_search(self.search_edit.text())
        elif self._search_mode == "cosplay":
            self.cosplay_page.start_search(self.search_edit.text())
        else:
            self.perform_search(self.search_edit.text())

    def focus_search(self) -> None:
        self.search_edit.setFocus(Qt.ShortcutFocusReason)
        self.search_edit.selectAll()

    def _escape(self) -> None:
        if self._reader_fullscreen:
            self.set_reader_fullscreen(False)
        elif self._current_key == "detail":
            self.detail_page._go_back()
        elif self._current_key == "gallery":
            if not self.gallery_page.handle_escape():
                self.navigate("home")
        elif self._current_key == "cosplay":
            if not self.cosplay_page.handle_escape():
                self.navigate("home")
        elif self.search_edit.hasFocus():
            self.search_edit.clearFocus()
        elif self._current_key == "reading":
            self.reading_page.handle_escape()

    def _open_download_dir(self) -> None:
        path = self.settings.download_dir
        path.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _update_storage_card(self) -> None:
        path = str(self.settings.download_dir)
        metrics = self.storage_label.fontMetrics()
        self.storage_label.setText(metrics.elidedText(path, Qt.ElideMiddle, 150))
        self.storage_label.setToolTip(path)

    # ------------------------------------------------------------------
    def _on_account_clicked(self) -> None:
        if self.service.is_logged_in:
            self.navigate("favorites")
        else:
            self.ctx.login()

    def _on_user_clicked(self) -> None:
        self._on_account_clicked()

    def on_login_success(self, profile: UserProfile, navigate: bool = True) -> None:
        self._update_user_ui(profile)
        self.favorites_page.on_login_changed(profile)
        self.settings_page.on_show()
        self.detail_page.on_login_changed()
        if navigate:
            self.navigate("favorites")
        QTimer.singleShot(200, lambda: self.run_checkin(manual=False))
        QTimer.singleShot(600, lambda: self.sync_history(manual=False))
        QTimer.singleShot(1000, lambda: self.sync_favorites(manual=False))

    def on_logout(self) -> None:
        self._update_user_ui()
        self.favorites_page.on_logout()
        self.settings_page.on_show()
        self.detail_page.on_login_changed()
        if self._current_key == "favorites":
            self.favorites_page.on_show()

    def _auto_startup_tasks(self) -> None:
        self.run_domain_detection(manual=False)
        if should_auto_check(self.settings):
            QTimer.singleShot(4000, lambda: self.run_update_check(manual=False))
        if not self.service.is_logged_in:
            return
        self.run_checkin(manual=False)
        self.sync_history(manual=False)
        self.sync_favorites(manual=False)

    def run_update_check(self, manual: bool = False) -> None:
        """Check GitHub Releases for a newer portable build."""
        if self._update_check_busy:
            if manual:
                self.toast("正在检查更新，请稍候…", "info")
            return
        self._update_check_busy = True
        if manual:
            self.toast("正在检查更新…", "info")
        repo = str(self.settings.get("update_repo", "") or UPDATE_REPO).strip()

        def done(result) -> None:
            self._update_check_busy = False
            mark_checked(self.settings)
            if result.status == UpdateStatus.AVAILABLE and result.release is not None:
                release = result.release
                if is_skipped(self.settings, release.tag):
                    if manual:
                        self.toast(f"当前 v{APP_VERSION} 已是最新版本（已跳过 {release.tag}）", "info")
                    return
                dialog = UpdateDialog(
                    release,
                    settings=self.settings,
                    proxy=self.proxy_resolver,
                    parent=self,
                )
                if dialog.exec() and dialog.skipped:
                    skip_release(self.settings, release.tag)
                return
            if manual:
                if result.status == UpdateStatus.UP_TO_DATE:
                    suffix = f" · {result.message}" if result.message else ""
                    self.toast(f"当前 v{APP_VERSION} 已是最新版本{suffix}", "success")
                else:
                    self.toast(f"检查更新失败：{result.message}", "error", 3800)
            elif result.status == UpdateStatus.FAILED:
                log.info("automatic update check failed: %s", result.message)

        def fail(message: str) -> None:
            self._update_check_busy = False
            if manual:
                self.toast(f"检查更新失败：{message}", "error", 3800)

        run_async(
            lambda: fetch_latest_release(
                settings=self.settings,
                proxy=self.proxy_resolver,
                repo=repo,
            ),
            on_result=done,
            on_error=fail,
        )

    def _restore_domain_button(self) -> None:
        try:
            self.settings_page.domain_btn.setEnabled(True)
            self.settings_page.domain_btn.setText("立即检测并保存")
        except Exception:
            pass

    def _maybe_expire_session(self, message: str) -> bool:
        markers = ("未登录", "登录状态已失效", "請先登入", "请先登入", "Authentication", "AuthExpired", "401", "user_missing")
        if not any(marker in str(message or "") for marker in markers):
            return False
        if not self.service.is_logged_in:
            return False
        try:
            self.service.clear_session()
            self.on_logout()
            self.toast("JM 登录状态已过期，请重新登录", "warning", 3600)
        except Exception:
            pass
        return True

    def run_domain_detection(self, manual: bool = False) -> None:
        if self._domain_busy:
            if manual:
                self.toast("正在检测 JM 域名，请稍候…", "info")
            return
        if not manual:
            if not bool(self.settings.get("jm_domain_auto_detect", True)):
                return
            last = float(self.settings.get("jm_domains_checked_at", 0) or 0)
            if self.settings.get("jm_domain_api_list", []) and time.time() - last < 12 * 3600:
                return
        self._domain_busy = True
        if manual:
            try:
                self.settings_page.domain_btn.setEnabled(False)
                self.settings_page.domain_btn.setText("检测中…")
            except Exception:
                pass
            self.toast("正在检测 JM 域名…", "info")

        def done(detection) -> None:
            self._domain_busy = False
            self._restore_domain_button()
            try:
                self.settings_page.refresh_domains_status()
            except Exception:
                pass
            if manual:
                api = "、".join(detection.api[:2]) or "无"
                html = "、".join(detection.html[:2]) or "无"
                self.toast(
                    f"JM 域名检测完成 · API：{api} · 网页：{html}",
                    "success" if (detection.api or detection.html) else "warning", 3600,
                )

        def fail(message: str) -> None:
            self._domain_busy = False
            self._restore_domain_button()
            if manual:
                self.toast(f"JM 域名检测失败：{message}", "error", 3500)

        run_async(self.service.detect_jm_domains, on_result=done, on_error=fail)

    def run_checkin(self, manual: bool = False) -> None:
        if not self.service.is_logged_in:
            if manual:
                self.toast("请先登录 JM 账号", "warning")
                self.ctx.login(False)
                if self.service.is_logged_in:
                    self.run_checkin(manual=True)
            return
        if self._checkin_busy:
            return
        if not manual:
            if not bool(self.settings.get("jm_auto_checkin", True)):
                return
            if str(self.settings.get("jm_last_checkin_date", "") or "") == time.strftime("%Y-%m-%d"):
                return
        self._checkin_busy = True

        def done(result) -> None:
            self._checkin_busy = False
            for refresh in (
                lambda: self.settings_page.checkin_btn.setEnabled(True),
                lambda: self.settings_page.refresh_account_status(),
                lambda: self.favorites_page.refresh_checkin_status(),
            ):
                try:
                    refresh()
                except Exception:
                    pass
            if manual or getattr(result, "status", "") == "checked_in":
                message = str(getattr(result, "message", "") or "签到成功")
                self.toast(message, "success" if getattr(result, "status", "") == "checked_in" else "info", 3000)

        def fail(message: str) -> None:
            self._checkin_busy = False
            try:
                self.settings_page.checkin_btn.setEnabled(True)
            except Exception:
                pass
            if not self._maybe_expire_session(message) and manual:
                self.toast(str(message or "签到失败"), "error", 3500)

        run_async(self.service.daily_checkin, on_result=done, on_error=fail)

    def sync_history(self, manual: bool = False) -> None:
        if not self.service.is_logged_in:
            if manual:
                self.toast("请先登录 JM 账号后再同步历史", "warning")
            return
        if self._history_sync_busy:
            return
        if not manual:
            if not bool(self.settings.get("jm_history_auto_sync", True)):
                return
            if time.time() - float(self.settings.get("jm_history_last_sync_at", 0) or 0) < 600:
                return
        self._history_sync_busy = True

        def done(stats) -> None:
            self._history_sync_busy = False
            try:
                self.reading_page.refresh_history()
            except Exception:
                pass
            if manual:
                stats = stats or {}
                self.toast(f"账号历史已同步：新增 {stats.get('added', 0)} 部，更新 {stats.get('updated', 0)} 部", "success")

        def fail(message: str) -> None:
            self._history_sync_busy = False
            if not self._maybe_expire_session(message) and manual:
                self.toast(str(message or "同步账号历史失败"), "error", 3500)

        run_async(self.service.sync_account_history, self.history, on_result=done, on_error=fail)

    def sync_favorites(self, manual: bool = False) -> None:
        if not self.service.is_logged_in:
            if manual:
                self.toast("请先登录 JM 账号后再同步收藏", "warning")
            return
        if self._favorites_sync_busy:
            return
        if not manual:
            if time.time() - float(self.settings.get("jm_favorites_last_sync_at", 0) or 0) < 600:
                return
        self._favorites_sync_busy = True

        def done(stats) -> None:
            self._favorites_sync_busy = False
            for refresh in (
                lambda: self.favorites_page.refresh_after_sync(),
                lambda: self.detail_page.refresh_favorite_state(),
                lambda: self.settings_page.refresh_account_status(),
            ):
                try:
                    refresh()
                except Exception:
                    pass
            if manual:
                stats = stats or {}
                self.toast(
                    f"收藏同步完成：账号 {stats.get('account_total', 0)} 部，本机新增 {stats.get('added', 0)} 部",
                    "success",
                )

        def fail(message: str) -> None:
            self._favorites_sync_busy = False
            if not self._maybe_expire_session(message) and manual:
                self.toast(str(message or "同步收藏失败"), "error", 3500)

        run_async(
            self.service.sync_account_favorites, self.local_favorites,
            push=True, on_result=done, on_error=fail,
        )

    def _update_user_ui(self, profile: UserProfile | None = None) -> None:
        profile = profile or self.service.profile
        logged = self.service.is_logged_in
        if logged:
            name = profile.display_name if profile else "JM 用户"
            elided = self.sidebar_user_name.fontMetrics().elidedText(name, Qt.ElideRight, 110)
            self.sidebar_user_name.setText(elided)
            self.sidebar_user_name.setToolTip(name)
            self.sidebar_user_meta.setText("查看我的收藏夹")
            self.sidebar_avatar.set_text(name[:1].upper())
            self.account_btn.setText(name if len(name) <= 10 else name[:9] + "…")
            self.account_btn.setIcon(icon("user", "#CC7435", 16))
        else:
            self.sidebar_user_name.setText("未登录")
            self.sidebar_user_meta.setText("点击登录 JM")
            self.sidebar_avatar.set_text("P")
            self.account_btn.setText("登录")
            self.account_btn.setIcon(icon("user", "#8C6B5A", 16))

    def toast(self, message: str, kind: str = "info", duration: int = 2600) -> None:
        if self._toast_manager:
            self._toast_manager.show(message, kind, duration)

    def _restore_window(self) -> None:
        screen = QGuiApplication.primaryScreen()
        available = screen.availableGeometry() if screen else None
        saved = self.settings.get("window", {}) or {}
        width = int(saved.get("width", 1440) or 1440)
        height = int(saved.get("height", 900) or 900)
        self.resize(
            max(self.minimumWidth(), min(width, 2200)),
            max(self.minimumHeight(), min(height, 1500)),
        )
        if available:
            self.move(
                available.x() + max(0, (available.width() - self.width()) // 2),
                available.y() + max(0, (available.height() - self.height()) // 2),
            )
            if bool(saved.get("maximized")):
                self.showMaximized()

    def closeEvent(self, event: QCloseEvent) -> None:
        active = self.downloads.stats()["active"]
        if active > 0:
            ok = ConfirmDialog.ask(
                self, "退出 PrismPic",
                f"还有 {active} 个下载任务正在进行。退出会中断下载，确定退出吗？",
                "退出", danger=True,
            )
            if not ok:
                event.ignore()
                return
            self.downloads.cancel_all()
            self.downloads.pool.waitForDone(3500)
        try:
            self.detail_page.save_reading_position()
            self.reading_page.shutdown()
        except Exception:
            pass
        QThreadPool.globalInstance().waitForDone(2500)
        try:
            self.gallery.shutdown()
        except Exception:
            pass
        try:
            from .upscale import UpscaleService
            UpscaleService.instance().shutdown()
        except Exception:
            pass
        try:
            from .covers import CoverLoader
            CoverLoader.instance().shutdown()
        except Exception:
            pass
        geometry = self.normalGeometry()
        self.settings.set(
            "window",
            {"width": geometry.width(), "height": geometry.height(), "maximized": self.isMaximized()},
        )
        self.settings.save()
        QApplication.instance().quit()
        super().closeEvent(event)

    def _poll_proxy(self) -> None:
        try:
            changed, config = self.proxy_resolver.poll(self._proxy_generation)
            if not changed:
                return
            self._proxy_generation = self.proxy_resolver.generation
            self._on_proxy_changed(config)
        except Exception:
            log.debug("proxy poll failed", exc_info=True)

    def _on_proxy_changed(self, config: ProxyConfig) -> None:
        log.info("system proxy changed: %s", config.describe())
        for fn in (
            lambda: apply_qt_proxy(config),
            lambda: self.service.sync_proxy(force=True),
            lambda: self.gallery.sync_proxy(config),
        ):
            try:
                fn()
            except Exception:
                log.debug("proxy refresh failed", exc_info=True)
        for refresh in (
            lambda: self.gallery_page.refresh_proxy_status(),
            lambda: self.settings_page.refresh_proxy_status(),
            lambda: self.toast(f"网络线路已自动切换：{config.describe()}", "success", 3200),
            lambda: QTimer.singleShot(800, lambda: self.run_domain_detection(manual=False)),
        ):
            try:
                refresh()
            except Exception:
                pass

    def _apply_light_titlebar(self) -> None:
        apply_dark_titlebar(self)
