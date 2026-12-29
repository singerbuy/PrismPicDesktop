"""Embedded QtWebEngine verification window with cookie sharing.

The dialog reuses the same proxy/UA/cookies as :class:`HttpClient`.  After the
user passes a Cloudflare-style challenge, all cookies for the site domain are
copied back into ``GalleryCookieStore`` and the failing request can be retried.
"""
from __future__ import annotations

import logging
import os
import re
import time
from ipaddress import ip_address
from typing import Iterable
from urllib.parse import urlsplit

from PySide6.QtCore import QCoreApplication, QTimer, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtNetwork import QNetworkCookie
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..config import GALLERY_WEBENGINE_DIR
from ..theme import apply_dark_titlebar
from .auto_cookie import STRONG_CLEARANCE_NAMES, import_system_cookies
from .cookies import _root_domain
from .proxy import apply_qt_proxy

log = logging.getLogger(__name__)

CHALLENGE_MARKERS = (
    "just a moment",
    "cf-challenge",
    "cf_chl_",
    "__cf_chl",
    "attention required",
    "challenge-platform",
    "checking your browser",
    "bot verification",
    "verifying that you are not a robot",
    "recaptcha",
    "cf-turnstile",
    "before entering the gallery",
    "正在验证您是否是真人",
    "请稍候",
)

# Sites whose access gate is not a Cloudflare challenge cookie but a dedicated
# domain cookie issued after their own verification form.
SITE_CLEARANCE_NAMES = {
    "gynodiversity": ("__Host-gd_until",),
}

# QtWebEngineWidgets must be imported before QApplication is created.  The
# gallery page is imported by MainWindow before app.main() creates QApplication,
# so this module-level import happens at the right time.
try:
    QCoreApplication.setAttribute(Qt.AA_ShareOpenGLContexts, True)
except Exception:
    pass

try:
    from PySide6.QtWebEngineCore import (
        QWebEngineLoadingInfo,
        QWebEnginePage,
        QWebEngineProfile,
    )
    from PySide6.QtWebEngineWidgets import QWebEngineView

    WEBENGINE_AVAILABLE = True
    WEBENGINE_IMPORT_ERROR = ""
except Exception as exc:  # pragma: no cover - depends on the build
    WEBENGINE_AVAILABLE = False
    WEBENGINE_IMPORT_ERROR = str(exc)
    QWebEngineLoadingInfo = None  # type: ignore[assignment]
    QWebEnginePage = None  # type: ignore[assignment]
    QWebEngineProfile = None  # type: ignore[assignment]
    QWebEngineView = None  # type: ignore[assignment]


def webengine_available() -> bool:
    return bool(WEBENGINE_AVAILABLE)


def _cookie_text(cookie: QNetworkCookie) -> tuple[str, str]:
    try:
        name = bytes(cookie.name()).decode("utf-8", "ignore")
        value = bytes(cookie.value()).decode("utf-8", "ignore")
        return name, value
    except Exception:
        return "", ""


def _domain_matches(host: str, domain: str) -> bool:
    host = (host or "").lower().strip(".")
    domain = (domain or "").lower().strip(".")
    if not domain:
        return True
    return host == domain or host.endswith("." + domain)


def _scoped_domain(host: str) -> str:
    root = _root_domain(host)
    if not root:
        return host
    try:
        ip_address(root)
        return root
    except ValueError:
        return f".{root}"


def open_external_url(url: str) -> bool:
    """Open a URL in the system browser, with a clipboard fallback.

    ``QDesktopServices`` silently returns False when Windows has no working
    browser association; falling back to ShellExecute and finally the clipboard
    gives the user a visible next step instead of a dead button.
    """
    url = (url or "").strip()
    if not url:
        return False
    try:
        if QDesktopServices.openUrl(QUrl(url)):
            return True
    except Exception:
        log.debug("QDesktopServices.openUrl failed", exc_info=True)
    if hasattr(os, "startfile"):
        try:
            os.startfile(url)  # type: ignore[attr-defined]
            return True
        except Exception:
            log.debug("os.startfile failed", exc_info=True)
    try:
        QGuiApplication.clipboard().setText(url)
    except Exception:
        pass
    return False


class BrowserVerificationDialog(QDialog):
    """Persistent-profile QtWebEngine window for human verification."""

    def __init__(
        self,
        service,
        site_id: str,
        parent: QWidget | None = None,
        start_url: str = "",
    ) -> None:
        super().__init__(parent)
        self.service = service
        self.site_id = str(site_id)
        self.adapter = service.adapter(self.site_id)
        self._start_url = start_url or f"{self.adapter.base_url}/"
        self._host = (urlsplit(self.adapter.base_url).hostname or "").lower()
        self._root = _root_domain(self._host)
        self._cookie_map: dict[tuple[str, str, str], dict] = {}
        self._initial_cookie_keys: set[tuple[str, str, str]] = set()
        self._auto_saved: set[tuple[str, str, str]] = set()
        self._auto_cookie = bool(
            service.settings.get("gallery_auto_cookie", True)
        )
        self._challenged = False
        self._html_checked = False
        self._non_challenge_streak = 0
        self._first_load_at = 0.0
        self._capturing = False
        self._accepted = False
        self._last_load_error = ""
        self._load_ok: bool | None = None
        self._profile = None
        self._view = None
        self._page = None
        self._poll = QTimer(self)
        self._poll.setInterval(2200)
        self._poll.timeout.connect(self._check_page)
        self._finish_timer = QTimer(self)
        self._finish_timer.setSingleShot(True)
        self._finish_timer.timeout.connect(self._finish_accept)
        self._auto_accept_timer = QTimer(self)
        self._auto_accept_timer.setSingleShot(True)
        self._auto_accept_timer.timeout.connect(self._try_auto_accept)
        self._fallback_timer = QTimer(self)
        self._fallback_timer.setSingleShot(True)
        self._fallback_timer.timeout.connect(self._try_fallback_url)
        self._fallback_stage = 0
        self._require_clearance = False
        self._gate_names = frozenset(
            SITE_CLEARANCE_NAMES.get(self.site_id) or STRONG_CLEARANCE_NAMES
        )
        try:
            info = service.http.last_request_info(self.site_id) or {}
            self._require_clearance = bool(info.get("challenge"))
        except Exception:
            pass
        self._gate_timer = QTimer(self)
        self._gate_timer.setInterval(1600)
        self._gate_timer.timeout.connect(self._auto_gate_step)
        self._gate_failures = 0
        self._system_import_pending = False
        self._system_import_result: list[dict] | None = None
        self._system_import_timer = QTimer(self)
        self._system_import_timer.setInterval(1200)
        self._system_import_timer.timeout.connect(self._check_system_import)
        self.setWindowTitle(f"站点验证 · {self.adapter.name}")
        self.setModal(True)
        self.resize(1240, 840)
        self.setMinimumSize(900, 640)
        try:
            _config = service.proxy.refresh()
            apply_qt_proxy(_config)
            # The dialog may have observed a proxy that was enabled elsewhere
            # (e.g. the system proxy toggled after startup); keep requests in
            # sync with the route the browser is about to use.
            service.http.sync_proxy(_config)
        except Exception:
            pass
        self._build()
        if WEBENGINE_AVAILABLE:
            try:
                self._build_web()
            except Exception as exc:
                log.warning("QtWebEngine window failed: %s", exc, exc_info=True)
                self._build_fallback(str(exc))
        else:
            self._build_fallback(WEBENGINE_IMPORT_ERROR)

    # -- UI --------------------------------------------------------------
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        bar = QFrame()
        bar.setStyleSheet(
            "QFrame { background: #FFFFFF; border-bottom: 1px solid #F0E2D8; }"
        )
        bar.setFixedHeight(58)
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(16, 8, 16, 8)
        bl.setSpacing(10)
        title = QLabel(f"{self.adapter.name} · 人机验证")
        title.setStyleSheet("color: #3A261D; font-size: 14px; font-weight: 700;")
        bl.addWidget(title)
        self.status = QLabel("正在加载站点页面…")
        self.status.setStyleSheet("color: #8C6B5A; font-size: 12px;")
        bl.addWidget(self.status)
        bl.addStretch(1)
        self.reload_btn = QPushButton("重新加载")
        self.reload_btn.setProperty("class", "soft")
        self.reload_btn.setCursor(Qt.PointingHandCursor)
        self.reload_btn.clicked.connect(self._reload_page)
        bl.addWidget(self.reload_btn)
        self.browser_btn = QPushButton("用系统浏览器打开")
        self.browser_btn.setProperty("class", "ghost")
        self.browser_btn.setCursor(Qt.PointingHandCursor)
        self.browser_btn.clicked.connect(self._open_system_browser)
        bl.addWidget(self.browser_btn)
        self.paste_btn = QPushButton("手动 Cookie")
        self.paste_btn.setProperty("class", "ghost")
        self.paste_btn.setCursor(Qt.PointingHandCursor)
        self.paste_btn.setToolTip("内置页面无法加载时，可粘贴系统浏览器中的 Cookie")
        self.paste_btn.clicked.connect(self._open_paste_dialog)
        bl.addWidget(self.paste_btn)
        self.done_btn = QPushButton("完成验证并重试")
        self.done_btn.setProperty("class", "primary")
        self.done_btn.setCursor(Qt.PointingHandCursor)
        self.done_btn.setMinimumWidth(132)
        self.done_btn.clicked.connect(self._accept_clicked)
        bl.addWidget(self.done_btn)
        cancel = QPushButton("取消")
        cancel.setProperty("class", "ghost")
        cancel.setCursor(Qt.PointingHandCursor)
        cancel.clicked.connect(self.reject)
        bl.addWidget(cancel)
        root.addWidget(bar)

        self.content = QWidget()
        self.content_layout = QVBoxLayout(self.content)
        self.content_layout.setContentsMargins(0, 0, 0, 0)
        self.content_layout.setSpacing(0)
        root.addWidget(self.content, 1)

        footer = QFrame()
        footer.setStyleSheet(
            "QFrame { background: #FFFFFF; border-top: 1px solid #F0E2D8; }"
        )
        footer.setFixedHeight(34)
        fl = QHBoxLayout(footer)
        fl.setContentsMargins(16, 4, 16, 4)
        hint = QLabel(
            "完成站点验证后点击右上角「完成验证并重试」；Cookie 会保存到图库会话，下次请求自动复用。"
        )
        hint.setStyleSheet("color: #8C6B5A; font-size: 11px;")
        fl.addWidget(hint)
        root.addWidget(footer)

    def _build_web(self) -> None:
        GALLERY_WEBENGINE_DIR.mkdir(parents=True, exist_ok=True)
        folder = GALLERY_WEBENGINE_DIR / self.site_id
        folder.mkdir(parents=True, exist_ok=True)
        profile = QWebEngineProfile(f"gallery-{self.site_id}", self)
        try:
            profile.setPersistentStoragePath(str(folder))
            profile.setCachePath(str(folder / "cache"))
            profile.setPersistentCookiesPolicy(
                QWebEngineProfile.PersistentCookiesPolicy.ForcePersistentCookies
            )
            profile.setHttpCacheType(QWebEngineProfile.HttpCacheType.DiskHttpCache)
        except Exception:
            log.debug("could not apply webengine profile paths", exc_info=True)
        saved_ua = ""
        try:
            mapping = self.service.settings.get("gallery_ua", {}) or {}
            saved_ua = str(mapping.get(self.site_id) or "").strip()
        except Exception:
            saved_ua = ""
        if saved_ua:
            profile.setHttpUserAgent(saved_ua)
        else:
            # Chromium's default UA contains "QtWebEngine/x.y"; some bot checks
            # reject that token.  Keep the engine's real Chrome version but
            # present a clean Chrome UA, which is then shared with requests.
            clean_ua = re.sub(
                r"\s*QtWebEngine/[\d.]+", "", profile.httpUserAgent()
            )
            clean_ua = re.sub(r"\s*Qt/[\d.]+", "", clean_ua).strip()
            if clean_ua:
                profile.setHttpUserAgent(clean_ua)
        self._profile = profile
        # A stale embedded-browser session (session cookie without clearance)
        # stops Cloudflare from issuing a fresh cf_clearance.  When a challenge
        # is active and no clearance cookie is stored, start from a clean
        # per-site cookie jar instead of replaying the stale state.
        needs_fresh = self._require_clearance and not self._has_valid_clearance(
            self.service.cookies.records(self.site_id)
        )
        if needs_fresh:
            try:
                profile.cookieStore().deleteAllCookies()
            except Exception:
                log.debug("could not clear stale webengine cookies", exc_info=True)
        else:
            self._preload_cookies(profile)
        try:
            profile.cookieStore().cookieAdded.connect(self._on_cookie_added)
        except Exception:
            pass
        page = QWebEnginePage(profile, profile)
        self._page = page
        view = QWebEngineView(self)
        view.setPage(page)
        self._view = view
        self.content_layout.addWidget(view)
        page.loadFinished.connect(self._on_load_finished)
        page.titleChanged.connect(self._on_title)
        try:
            page.loadingChanged.connect(
                lambda info: self._on_loading_changed(info)
            )
        except Exception:
            pass
        try:
            page.renderProcessTerminated.connect(
                lambda *args: self._on_render_terminated(*args)
            )
        except Exception:
            pass
        view.load(QUrl(self._start_url))
        self._poll.start()

    def _build_fallback(self, reason: str = "") -> None:
        # Drop a partially-created WebEngine profile so the dialog uses paste.
        self._view = None
        self._page = None
        self._profile = None
        box = QWidget()
        layout = QVBoxLayout(box)
        layout.setContentsMargins(30, 24, 30, 24)
        layout.setSpacing(12)
        title = QLabel("当前构建未启用内置浏览器")
        title.setStyleSheet("color: #3A261D; font-size: 18px; font-weight: 700;")
        layout.addWidget(title)
        detail = QLabel(
            "可以点击上方「用系统浏览器打开」完成验证，然后把 Cookie 粘贴到下面。\n"
            "支持浏览器 DevTools 复制的 `name=value; name2=value2`，"
            "或 cookies.txt（Netscape 7 列格式）。"
        )
        detail.setWordWrap(True)
        detail.setStyleSheet("color: #8C6B5A; font-size: 12px;")
        layout.addWidget(detail)
        self.paste = QPlainTextEdit()
        self.paste.setPlaceholderText(
            "例如：\ncf_clearance=xxxxx; __cf_bm=yyyyy\n"
            "或 Netscape cookies.txt 的整段内容"
        )
        self.paste.setMinimumHeight(220)
        layout.addWidget(self.paste, 1)
        if reason:
            note = QLabel(f"内置浏览器不可用：{reason}")
            note.setWordWrap(True)
            note.setStyleSheet("color: #CC7435; font-size: 11px;")
            layout.addWidget(note)
        self.content_layout.addWidget(box)
        self.done_btn.setText("保存 Cookie 并重试")

    # -- cookie plumbing --------------------------------------------------
    def _preload_cookies(self, profile) -> None:
        try:
            records = self.service.cookies.records(self.site_id)
            if not records:
                return
            origin = QUrl(f"{self.adapter.base_url}/")
            store = profile.cookieStore()
            for record in records:
                name = str(record.get("name") or "")
                value = str(record.get("value") or "")
                if not name:
                    continue
                domain = str(record.get("domain") or "").lstrip(".")
                if domain:
                    domain = _scoped_domain(domain)
                else:
                    domain = _scoped_domain(self._host)
                cookie = QNetworkCookie(name.encode("utf-8"), value.encode("utf-8"))
                cookie.setDomain(domain)
                cookie.setPath(str(record.get("path") or "/"))
                cookie.setSecure(bool(record.get("secure")))
                expires = int(record.get("expires") or 0)
                if expires > 0:
                    try:
                        from PySide6.QtCore import QDateTime

                        cookie.setExpirationDate(
                            QDateTime.fromSecsSinceEpoch(expires)
                        )
                    except Exception:
                        pass
                store.setCookie(cookie, origin)
                self._initial_cookie_keys.add(
                    (name, str(domain or "").lower().lstrip("."), str(record.get("path") or "/"))
                )
        except Exception:
            log.debug("could not preload cookies into webengine", exc_info=True)

    def _cookie_record(self, cookie: QNetworkCookie) -> dict:
        name, value = _cookie_text(cookie)
        try:
            domain = bytes(cookie.domain()).decode("utf-8", "ignore").strip()
        except Exception:
            domain = ""
        if not domain:
            domain = self._host
        try:
            path = bytes(cookie.path()).decode("utf-8", "ignore") or "/"
        except Exception:
            path = "/"
        expires = 0
        try:
            date = cookie.expirationDate()
            if date.isValid():
                expires = int(date.toSecsSinceEpoch())
        except Exception:
            expires = 0
        return {
            "name": name,
            "value": value,
            "domain": domain.lower().lstrip("."),
            "path": path if path.startswith("/") else "/" + path,
            "secure": bool(cookie.isSecure()),
            "expires": expires,
        }

    def _persist_live_cookie(self, record: dict, key: tuple[str, str, str]) -> None:
        """Write a newly acquired cookie to disk immediately.

        Cookies are saved as soon as the browser sets them, so closing the
        window (or a crash during verification) never loses a valid clearance.
        """
        if key in self._auto_saved or not self._record_related(record):
            return
        expires = int(record.get("expires") or 0)
        if expires and expires <= int(time.time()):
            return
        try:
            self.service.cookies.update_records(
                self.site_id, [record], merge=True
            )
            self._auto_saved.add(key)
            log.info(
                "auto verification cookie saved: site=%s name=%s domain=%s",
                self.site_id,
                record["name"],
                record["domain"],
            )
        except Exception:
            log.debug("could not persist live verification cookie", exc_info=True)

    def _on_cookie_added(self, cookie: QNetworkCookie) -> None:
        record = self._cookie_record(cookie)
        if not record["name"]:
            return
        key = (record["name"], record["domain"], record["path"])
        is_new = key not in self._cookie_map and key not in self._initial_cookie_keys
        self._cookie_map[key] = record
        if self._auto_cookie and not self._accepted:
            self._persist_live_cookie(record, key)
            if is_new and self._is_clearance_record(record):
                # A fresh clearance cookie means the challenge/gate just
                # accepted; wait briefly for the redirect page.
                self.status.setText("已自动获取验证 Cookie，正在确认…")
                self._auto_accept_timer.start(1200)
        if self._capturing:
            # loadAllCookies() emits asynchronously; debounce until the stream
            # goes quiet so late cookies are not missed.
            self._finish_timer.start(1000)

    def _is_clearance_record(self, record: dict) -> bool:
        if str(record.get("name") or "") not in self._gate_names:
            return False
        expires = int(record.get("expires") or 0)
        return not expires or expires > int(time.time())

    def _has_valid_clearance(self, records: Iterable[dict]) -> bool:
        return any(self._is_clearance_record(item) for item in records or ())

    def _record_related(self, record: dict) -> bool:
        domain = str(record.get("domain") or "").lstrip(".").lower()
        if not domain:
            return True
        if _domain_matches(self._host, domain):
            return True
        return bool(self._root) and _root_domain(domain) == self._root

    def _read_cookie_records(self) -> list[dict]:
        now = int(time.time())
        result: list[dict] = []
        seen: set[tuple[str, str, str]] = set()
        for record in self._cookie_map.values():
            if not record.get("name") or not self._record_related(record):
                continue
            expires = int(record.get("expires") or 0)
            if expires and expires <= now:
                continue
            key = (
                str(record["name"]),
                str(record.get("domain") or ""),
                str(record.get("path") or "/"),
            )
            if key in seen:
                continue
            seen.add(key)
            result.append(dict(record))
        return result

    def _records_from_mapping(self, cookies: dict[str, str]) -> list[dict]:
        domain = _scoped_domain(self._host)
        return [
            {
                "name": str(name),
                "value": str(value),
                "domain": domain,
                "path": "/",
                "secure": self.adapter.base_url.startswith("https://"),
                "expires": 0,
            }
            for name, value in (cookies or {}).items()
            if str(name)
        ]

    # -- page state ------------------------------------------------------
    def _on_loading_changed(self, info) -> None:
        try:
            code = int(info.errorCode())
            error = str(info.errorString() or "").strip()
            url = info.url().toString() if info.url() is not None else ""
        except Exception:
            return
        if code == 0 or not error:
            return
        self._load_ok = False
        self._last_load_error = f"{error}（{code}）"
        log.warning("verification page load failed: %s (%s) url=%s", error, code, url)
        self.status.setText(
            f"页面加载失败：{error}（{code}）；可点「手动 Cookie」继续"
        )

    def _on_render_terminated(self, *_args) -> None:
        log.warning("verification render process terminated: %s", _args)
        self.status.setText(
            "内置浏览器渲染进程异常；可点「手动 Cookie」或「用系统浏览器打开」"
        )

    def _on_load_finished(self, ok: bool) -> None:
        self._load_ok = bool(ok)
        if not ok:
            if getattr(self, "_last_load_error", ""):
                self.status.setText(
                    f"页面加载失败：{self._last_load_error}；"
                    "可点「手动 Cookie」继续"
                )
            else:
                self.status.setText("页面加载失败，可点击「重新加载」")
            return
        self._last_load_error = ""
        if not self._first_load_at:
            self._first_load_at = time.monotonic()
        self.status.setText("页面已加载，请完成验证后点击右上角按钮")
        QTimer.singleShot(1200, self._check_page)
        if self._auto_cookie:
            self._auto_accept_timer.start(2500)
            if self.site_id in SITE_CLEARANCE_NAMES:
                self._gate_timer.start(1200)
            elif self._require_clearance and self._fallback_stage == 0:
                self._fallback_timer.start(10000)

    def _on_title(self, title: str) -> None:
        if title and title.strip():
            self.setWindowTitle(f"站点验证 · {self.adapter.name} · {title[:40]}")

    def _check_page(self) -> None:
        page = self._page
        if page is None or self._load_ok is False:
            return
        try:
            page.toHtml(self._on_html)
        except Exception:
            pass

    def _on_html(self, html: str) -> None:
        if self._load_ok is False:
            return
        lowered = (html or "").lower()
        challenged = any(marker in lowered for marker in CHALLENGE_MARKERS)
        self._challenged = challenged
        self._html_checked = True
        self._non_challenge_streak = 0 if challenged else self._non_challenge_streak + 1
        if challenged:
            self.status.setText("仍在等待站点验证…")
        else:
            self.status.setText("未检测到验证页，确认已通过后点击「完成验证并重试」")
            if self._auto_cookie:
                self._auto_accept_timer.start(1200)

    def _try_auto_accept(self) -> None:
        """Auto-persist and close once the embedded browser passed verification."""
        if not self._auto_cookie or self._accepted or self._capturing:
            return
        if self._profile is None or self._load_ok is not True:
            return
        records = self._read_cookie_records()
        if not records:
            self._auto_accept_timer.start(1500)
            return
        new_records = [
            item
            for item in records
            if (item["name"], item["domain"], item["path"])
            not in self._initial_cookie_keys
        ]
        has_new_clearance = any(
            self._is_clearance_record(item) for item in new_records
        )
        # A challenge requires an explicit clearance cookie; a plain session
        # cookie alone means the challenge has not actually passed.
        if self._require_clearance and not has_new_clearance:
            expected = "/".join(sorted(self._gate_names))
            self.status.setText(f"等待站点验证凭证（{expected}）…")
            self._auto_accept_timer.start(1500)
            return
        # A fresh clearance cookie (cf_clearance / __cf_bm) is the strongest
        # signal.  Without one, require two consecutive non-challenge HTML
        # snapshots after a short dwell so the initial challenge page's own
        # loadFinished cannot close the dialog prematurely.
        settled = (
            self._non_challenge_streak >= 2
            and not self._challenged
            and bool(new_records)
            and (time.monotonic() - self._first_load_at) >= 5.0
        )
        if not has_new_clearance and not settled:
            self._auto_accept_timer.start(1500)
            return
        ua = ""
        try:
            ua = self._profile.httpUserAgent() or ""
        except Exception:
            ua = ""
        self.status.setText("已自动获取并保存验证 Cookie…")
        log.info(
            "auto verification accepted: site=%s records=%d new=%d challenged=%s",
            self.site_id,
            len(records),
            len(new_records),
            self._challenged,
        )
        self._save_and_accept(records, ua, source="webengine-auto")

    def _try_fallback_url(self) -> None:
        """Retry verification on the homepage when the API URL stalls.

        Cloudflare issues ``cf_clearance`` on the root domain when the homepage
        challenge is solved; that cookie also authorises API requests.  Some
        sites only show a solvable challenge on the homepage, others only on
        the challenged API URL, so alternate between the two automatically.
        """
        if not self._auto_cookie or self._accepted or self._view is None:
            return
        if self.site_id in SITE_CLEARANCE_NAMES:
            return
        new_records = [
            item
            for item in self._read_cookie_records()
            if (item["name"], item["domain"], item["path"])
            not in self._initial_cookie_keys
        ]
        if any(self._is_clearance_record(item) for item in new_records):
            self._try_auto_accept()
            return
        home = f"{self.adapter.base_url.rstrip('/')}/"
        current = ""
        try:
            current = self._view.url().toString()
        except Exception:
            pass
        if self._fallback_stage == 0 and current != home:
            self._fallback_stage = 1
            self.status.setText("正在切换到站点首页触发人机验证…")
            self._view.load(QUrl(home))
            self._fallback_timer.start(22000)
        elif self._fallback_stage == 1 and self._start_url != home:
            self._fallback_stage = 2
            self.status.setText("正在切回验证页面…")
            self._view.load(QUrl(self._start_url))
            self._fallback_timer.start(20000)

    def _auto_gate_step(self) -> None:
        """Auto-fill the agreement checkbox and submit Turnstile when ready."""
        if not self._auto_cookie or self._accepted or self._page is None:
            self._gate_timer.stop()
            return
        if self._has_valid_clearance(self._read_cookie_records()):
            self._gate_timer.stop()
            self._try_auto_accept()
            return
        script = """(function(){
          var form = document.getElementById('entry-form');
          if (!form) return 'no-form';
          var agree = form.querySelector('[name=agree]');
          if (agree && !agree.checked) {
            agree.checked = true;
            agree.dispatchEvent(new Event('change', {bubbles:true}));
          }
          var statusEl = document.getElementById('entry-status');
          var text = statusEl ? (statusEl.textContent || '') : '';
          if (text.toLowerCase().indexOf('could not be completed') >= 0) {
            if (window.turnstile && window.turnstile.reset) window.turnstile.reset();
            return 'reset-turnstile';
          }
          var tokenEl = form.querySelector('[name=cf-turnstile-response]');
          var token = tokenEl ? tokenEl.value : '';
          if (!token) return 'waiting-turnstile';
          var submit = form.querySelector('button[type=submit]');
          if (submit && !submit.disabled) { submit.click(); return 'submitted'; }
          return 'checking';
        })()"""
        try:
            self._page.runJavaScript(script, self._on_gate_step_result)
        except Exception:
            log.debug("gate auto step failed", exc_info=True)

    def _on_gate_step_result(self, result) -> None:
        state = str(result or "")
        if state == "submitted":
            self.status.setText("已自动提交站点人机验证，正在等待访问 Cookie…")
        elif state == "waiting-turnstile":
            self.status.setText("已勾选内容确认，等待 Turnstile 自动验证…")
        elif state == "reset-turnstile":
            self._gate_failures += 1
            self.status.setText("内置浏览器验证未通过，正在自动重试…")
            if self._gate_failures >= 2 and not self._system_import_pending:
                self._start_system_cookie_import()

    def _start_system_cookie_import(self) -> None:
        """Fall back to verified cookies from installed Chrome/Edge/Firefox."""
        import threading

        self._system_import_pending = True
        self.status.setText("正在尝试从系统浏览器读取已通过的验证 Cookie…")

        def worker() -> None:
            try:
                records = import_system_cookies(self.service, self.site_id)
            except Exception:
                log.debug("system cookie import failed", exc_info=True)
                records = []
            self._system_import_result = list(records or [])

        threading.Thread(target=worker, daemon=True).start()
        self._system_import_timer.start(1000)

    def _check_system_import(self) -> None:
        if self._system_import_result is None:
            return
        records = self._system_import_result
        self._system_import_result = None
        self._system_import_timer.stop()
        self._system_import_pending = False
        valid = [item for item in records if self._is_clearance_record(item)]
        if valid:
            self.status.setText("已从系统浏览器获取验证 Cookie，正在保存…")
            ua = ""
            try:
                ua = self._profile.httpUserAgent() if self._profile is not None else ""
            except Exception:
                ua = ""
            self._save_and_accept(records, ua, source="system-browser")
        elif self.site_id in SITE_CLEARANCE_NAMES:
            self.status.setText(
                "内置浏览器未通过站点验证；请点「用系统浏览器打开」完成一次验证，"
                "再点「手动 Cookie」中的自动获取"
            )

    def _reload_page(self) -> None:
        if self._view is not None:
            self._load_ok = None
            self._last_load_error = ""
            self._view.reload()
            self._poll.start()
            self.status.setText("正在重新加载…")

    def _open_system_browser(self) -> None:
        if open_external_url(self._start_url):
            self.status.setText("已尝试用系统浏览器打开验证页面…")
        else:
            self.status.setText(
                "无法启动系统浏览器；验证链接已复制到剪贴板，请手动打开"
            )

    def _open_paste_dialog(self) -> None:
        dialog = CookiePasteDialog(self.service, self.site_id, self)
        if dialog.exec() == QDialog.Accepted:
            records = list(getattr(dialog, "last_records", []) or [])
            if records:
                self._save_and_accept(records, "", source="paste")
            else:
                self._accepted = True
                self.accept()

    # -- accept ----------------------------------------------------------
    def _accept_clicked(self) -> None:
        if not WEBENGINE_AVAILABLE or self._profile is None:
            self._accept_fallback()
            return
        if self._accepted:
            return
        self.status.setText("正在等待 Cookie 落盘…")
        self.done_btn.setEnabled(False)
        self._capturing = True
        try:
            self._profile.cookieStore().loadAllCookies()
        except Exception as exc:
            self._capturing = False
            self.status.setText(f"读取 Cookie 失败：{exc}")
            self.done_btn.setEnabled(True)
            return
        # cookieAdded() resets this debounce; if no cookies arrive we still
        # finish and report the empty result explicitly.
        self._finish_timer.start(1200)

    def _finish_accept(self) -> None:
        self._capturing = False
        records = self._read_cookie_records()
        if not records:
            self.status.setText(
                "未抓到可用 Cookie（目标域名/根域/API 子域均无匹配）；"
                "请确认验证已通过，或使用「手动 Cookie」"
            )
            self.done_btn.setEnabled(True)
            return
        ua = ""
        try:
            ua = self._profile.httpUserAgent() if self._profile is not None else ""
        except Exception:
            ua = ""
        self._save_and_accept(records, ua, source="webengine")

    def _accept_fallback(self) -> None:
        text = self.paste.toPlainText().strip()
        if not text:
            self.status.setText("请先粘贴 Cookie")
            return
        cookies = parse_cookie_text(text, self.adapter.base_url)
        if not cookies:
            self.status.setText("未能解析出 Cookie，请检查格式")
            return
        self._save_and_accept(
            self._records_from_mapping(cookies), "", source="paste"
        )

    def _browser_via_proxy(self, target: str = "") -> bool:
        """Match the route Chromium actually uses.

        Chromium follows the Windows system proxy on its own unless an explicit
        ``--proxy-server`` was pinned at startup (manual proxy mode), so asking
        the shared resolver — including the bypass list — is the accurate
        answer for both modes and for a proxy enabled after launch.
        """
        try:
            if target:
                return bool(self.service.proxy.proxies_for(target))
            return bool(self.service.proxy.config().enabled)
        except Exception:
            return False

    def _save_and_accept(
        self, records: list[dict], user_agent: str, *, source: str
    ) -> None:
        try:
            self.service.cookies.update_records(
                self.site_id, records, merge=True
            )
            if user_agent:
                self.service.http.set_user_agent(self.site_id, user_agent)
                try:
                    self.service.settings.save()
                except Exception:
                    pass
            target = f"{self.adapter.base_url}/"
            via_proxy = self._browser_via_proxy(target)
            route = "未知"
            try:
                # A previous 403 may have learned a failing route. Drop it,
                # then bind the route that just worked in the browser.
                self.service.http.forget_host_route(target)
                self.service.http.remember_route(target, via_proxy)
                if via_proxy:
                    try:
                        proxy_url = self.service.proxy.config().primary_url
                    except Exception:
                        proxy_url = ""
                    route = f"代理 {proxy_url}".strip()
                else:
                    route = "直连"
            except Exception:
                log.debug("could not bind verification route", exc_info=True)
            names = ", ".join(
                f"{item.get('name')}@{item.get('domain') or self._host}"
                for item in records[:20]
            )
            log.info(
                "verification cookie writeback: site=%s target=%s source=%s "
                "cookies=%d [%s] ua=%s route=%s",
                self.site_id,
                target,
                source,
                len(records),
                names,
                (user_agent or "(unchanged)")[:90],
                route,
            )
            self._accepted = True
            self.status.setText(
                f"已保存 {len(records)} 个 Cookie（{source}）· "
                f"UA 已同步 · 线路：{route}"
            )
            self.accept()
        except Exception as exc:
            self.status.setText(f"保存 Cookie 失败：{exc}")
            self.done_btn.setEnabled(True)

    # -- lifecycle -------------------------------------------------------
    def showEvent(self, event) -> None:
        super().showEvent(event)
        apply_dark_titlebar(self)

    def closeEvent(self, event) -> None:
        self._poll.stop()
        self._finish_timer.stop()
        self._auto_accept_timer.stop()
        self._fallback_timer.stop()
        self._gate_timer.stop()
        self._system_import_timer.stop()
        try:
            if self._view is not None:
                self._view.stop()
        except Exception:
            pass
        try:
            page = self._page
            profile = self._profile
            self._page = None
            self._profile = None
            if page is not None:
                if profile is not None:
                    # QWebEngineProfile must outlive its page; releasing it
                    # first logs "profile still has a page" warnings.
                    page.destroyed.connect(
                        lambda *_args, p=profile: p.deleteLater()
                    )
                page.deleteLater()
            elif profile is not None:
                profile.deleteLater()
            if self._view is not None:
                self._view.deleteLater()
                self._view = None
        except Exception:
            pass
        super().closeEvent(event)


class CookiePasteDialog(QDialog):
    """Fallback used when QtWebEngine is unavailable (light builds)."""

    def __init__(self, service, site_id: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.service = service
        self.site_id = site_id
        self.adapter = service.adapter(site_id)
        self.last_records: list[dict] = []
        self.setWindowTitle(f"站点验证 · {self.adapter.name}")
        self.setModal(True)
        self.resize(720, 520)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(12)
        title = QLabel("当前构建未内置浏览器")
        title.setStyleSheet("color: #3A261D; font-size: 18px; font-weight: 700;")
        layout.addWidget(title)
        hint = QLabel(
            "点击「用系统浏览器打开」完成验证，然后从浏览器 DevTools 或 cookies.txt "
            "复制 Cookie 粘贴到下面。"
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #8C6B5A; font-size: 12px;")
        layout.addWidget(hint)
        open_btn = QPushButton("用系统浏览器打开")
        open_btn.setProperty("class", "soft")
        open_btn.clicked.connect(
            lambda: self._open_system_browser()
        )
        layout.addWidget(open_btn)
        self.auto_btn = QPushButton("自动从系统浏览器获取 Cookie")
        self.auto_btn.setProperty("class", "primary")
        self.auto_btn.setCursor(Qt.PointingHandCursor)
        self.auto_btn.clicked.connect(self._auto_import)
        layout.addWidget(self.auto_btn)
        self.text = QPlainTextEdit()
        self.text.setPlaceholderText("cf_clearance=...; __cf_bm=...")
        layout.addWidget(self.text, 1)
        self.status = QLabel("")
        self.status.setStyleSheet("color: #CC7435; font-size: 11px;")
        layout.addWidget(self.status)
        actions = QHBoxLayout()
        actions.addStretch(1)
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        ok = QPushButton("保存 Cookie")
        ok.setProperty("class", "primary")
        ok.clicked.connect(self._accept)
        actions.addWidget(cancel)
        actions.addWidget(ok)
        layout.addLayout(actions)
        self._auto_imported = False
        if bool(service.settings.get("gallery_auto_cookie", True)):
            QTimer.singleShot(350, self._auto_import)

    def _auto_import(self) -> None:
        """Read verified cookies from installed Edge/Chrome/Firefox profiles."""
        records = import_system_cookies(self.service, self.site_id)
        if not records:
            self.status.setStyleSheet("color: #8C6B5A; font-size: 11px;")
            self.status.setText(
                "未在系统浏览器中找到该站点 Cookie；"
                "请点上方「用系统浏览器打开」完成验证后再点自动获取"
            )
            return
        self.last_records = records
        names = ", ".join(sorted({str(item.get("name") or "") for item in records})[:10])
        clearance = "（含验证凭证）" if any(
            str(item.get("name") or "") in STRONG_CLEARANCE_NAMES
            for item in records
        ) else ""
        self.status.setStyleSheet("color: #2E9E5B; font-size: 11px;")
        self.status.setText(
            f"已自动从系统浏览器保存 {len(records)} 个 Cookie{clearance}：{names}"
        )
        log.info(
            "auto system browser cookie import accepted: site=%s records=%d",
            self.site_id,
            len(records),
        )
        if not self._auto_imported:
            self._auto_imported = True
            QTimer.singleShot(600, self.accept)

    def _open_system_browser(self) -> None:
        url = str(getattr(self.adapter, "verification_url", "") or "").strip()
        if not url:
            url = f"{self.adapter.base_url}/"
        if open_external_url(url):
            self.status.setStyleSheet("color: #2E9E5B; font-size: 11px;")
            self.status.setText("已尝试用系统浏览器打开验证页面…")
        else:
            self.status.setStyleSheet("color: #CC7435; font-size: 11px;")
            self.status.setText("无法启动系统浏览器；验证链接已复制到剪贴板")

    def _accept(self) -> None:
        cookies = parse_cookie_text(
            self.text.toPlainText(), self.adapter.base_url
        )
        if not cookies:
            self.status.setText("未能解析出 Cookie，请检查格式")
            return
        host = (urlsplit(self.adapter.base_url).hostname or "").lower()
        domain = _scoped_domain(host)
        records = [
            {
                "name": name,
                "value": value,
                "domain": domain,
                "path": "/",
                "secure": self.adapter.base_url.startswith("https://"),
                "expires": 0,
            }
            for name, value in cookies.items()
        ]
        self.last_records = records
        self.service.cookies.update_records(self.site_id, records, merge=True)
        self.accept()


def parse_cookie_text(text: str, base_url: str) -> dict[str, str]:
    """Parse ``name=value; ...`` or a Netscape cookies.txt block."""
    host = urlsplit(base_url).hostname or ""
    result: dict[str, str] = {}
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_") :]
        elif line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) >= 7:
            domain, _flag, _path, _secure, _expiry, name, value = fields[:7]
            clean_domain = domain.lstrip(".")
            if host and clean_domain:
                same_root = _root_domain(clean_domain) == _root_domain(host)
                if not _domain_matches(host, clean_domain) and not same_root:
                    continue
            if name:
                result[name] = value
            continue
        for part in line.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            name, _, value = part.partition("=")
            name = name.strip()
            if name:
                result[name] = value.strip()
    return result


def open_verification(
    service,
    site_id: str,
    parent: QWidget | None = None,
    start_url: str = "",
) -> bool:
    """Show the embedded browser (or paste fallback); True when accepted."""
    try:
        if webengine_available():
            dialog = BrowserVerificationDialog(
                service, site_id, parent, start_url=start_url
            )
        else:
            dialog = CookiePasteDialog(service, site_id, parent)
    except Exception as exc:
        log.warning("could not open verification dialog: %s", exc, exc_info=True)
        try:
            dialog = CookiePasteDialog(service, site_id, parent)
        except Exception:
            return False
    try:
        result = dialog.exec()
    finally:
        try:
            dialog.deleteLater()
        except Exception:
            pass
    return result == QDialog.Accepted
