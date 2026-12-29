"""Application context passed to every page (avoids widget globals)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from .config import SEARCH_TYPE_TAG
from .workers import run_async


@dataclass
class AppContext:
    service: Any
    settings: Any
    downloads: Any
    history: Any
    window: Any
    proxy: Any = None
    gallery: Any = None
    local_favorites: Any = None

    # -- navigation ------------------------------------------------------
    def toast(self, message: str, kind: str = "info", duration: int = 2600) -> None:
        self.window.toast(message, kind, duration)

    def open_detail(self, album_id: str, from_page: str | None = None) -> None:
        self.window.show_detail(str(album_id), from_page=from_page)

    def open_category(self, category_id: str, category_name: str) -> None:
        self.window.show_category(category_id, category_name)

    def go_search(self, query: str) -> None:
        self.window.perform_search(query, force_search_page=True)

    def go_tag_search(self, tag: str) -> None:
        tag = (tag or "").strip()
        if tag:
            self.window.perform_search(
                tag,
                force_search_page=True,
                search_type=SEARCH_TYPE_TAG,
                reset_filters=True,
            )

    def focus_search(self) -> None:
        self.window.focus_search()

    def go_page(self, key: str) -> None:
        self.window.navigate(key)

    # -- downloads -------------------------------------------------------
    def download_album(self, album_id: str, title: str = "") -> None:
        self.toast(f"正在解析「{title or ('JM' + album_id)}」的章节…", "info")

        def done(detail):
            if not detail.chapters:
                self.toast("该作品没有可下载的章节", "warning")
                return
            count = self.downloads.enqueue_detail(detail, detail.chapters)
            if count:
                self.toast(f"已加入 {count} 个章节，可在下载页查看进度", "success")

        run_async(
            self.service.album_detail,
            album_id,
            on_result=done,
            on_error=lambda msg: self.toast(msg, "error", 3500),
        )

    def download_albums(self, album_ids: Iterable[str], titles: dict | None = None) -> None:
        ids = [str(a) for a in album_ids]
        if not ids:
            return
        titles = titles or {}
        self.toast(f"正在解析 {len(ids)} 部作品的章节…", "info")

        def fetch_all():
            details = []
            errors = []
            for aid in ids:
                try:
                    details.append(self.service.album_detail(aid))
                except Exception as exc:
                    errors.append((aid, str(exc)))
            return details, errors

        def done(payload):
            details, errors = payload
            total = 0
            for detail in details:
                total += self.downloads.enqueue(
                    detail.id, detail.title, detail.chapters, notify=False
                )
            if total:
                self.toast(f"已加入 {total} 个章节到下载队列", "success")
            if errors:
                self.toast(f"{len(errors)} 部作品解析失败，其余已加入队列", "warning", 3500)

        run_async(
            fetch_all,
            on_result=done,
            on_error=lambda msg: self.toast(msg, "error", 3500),
        )

    # -- account ---------------------------------------------------------
    def login(self, navigate: bool = True) -> None:
        from .widgets.dialogs import LoginDialog

        dialog = LoginDialog(self.service, self.window)
        if dialog.exec():
            profile = dialog.profile
            self.window.on_login_success(profile, navigate=navigate)
            self.toast(f"欢迎回来，{profile.display_name}", "success")

    def logout(self) -> None:
        self.service.clear_session()
        self.window.on_logout()
        self.toast("已退出登录", "info")
