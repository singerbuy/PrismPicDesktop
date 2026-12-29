"""JMComic service layer built on top of the upstream ``jmcomic`` package.

All network operations are synchronous; the UI calls them from worker threads.
A client is kept per thread because the upstream client owns an HTTP session and
domain rotation state.  Cookies are re-applied whenever the login generation
changes.
"""
from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
from typing import Any, Iterable

from jmcomic import JmMagicConstants, JmModuleConfig, JmOption, JmcomicText

from .config import (
    CACHE_DIR,
    CATEGORIES,
    RANKING_CACHE_FILE,
    SEARCH_TYPE_TAG,
    SESSION_FILE,
    ensure_dirs,
)
from .net.proxy import ProxyConfig, ProxyResolver, shared_resolver
from .jm_domains import (
    FALLBACK_API_DOMAINS,
    FALLBACK_HTML_DOMAINS,
    DomainDetection,
    detect_domains,
)
from .models import (
    AlbumComment,
    AlbumDetail,
    AlbumSummary,
    ChapterInfo,
    CheckinResult,
    CommentPage,
    FavoriteFolder,
    FavoritesPage,
    SearchResult,
    UserProfile,
)

log = logging.getLogger(__name__)

_ID_RE = re.compile(r"^(?:JM)?(\d{3,9})$", re.IGNORECASE)

# Used only when the JM category API cannot be reached.  The live category
# API returns these same blocks (plus the type list) from get_categories().
_FALLBACK_FILTER_TAGS = [
    "劇情向", "校園", "純愛", "人妻", "師生", "近親", "百合", "YAOI", "性轉",
    "NTR", "偽娘", "癡女", "全彩", "女性向", "蘿莉", "禦姐", "熟女", "正太",
    "巨乳", "貧乳", "女王", "教師", "女僕", "護士", "泳裝", "眼鏡", "連褲襪",
    "其他制服", "兔女郎", "群交", "足交", "SM", "肛交", "阿黑顏", "藥物",
    "扶他", "調教", "野外露出", "催眠", "自慰", "觸手", "獸交", "CG集",
    "重口", "獵奇", "非H", "血腥暴力",
]


def parse_jm_id(value: str) -> str | None:
    text = (value or "").strip()
    if not text:
        return None
    match = _ID_RE.match(text)
    if match:
        return match.group(1)
    # URLs such as https://18comic.vip/album/123456/
    match = re.search(r"/(?:album|photo)/(\d+)", text)
    if match:
        return match.group(1)
    return None


def _clean_tags(tags: Any) -> list[str]:
    result: list[str] = []
    for item in tags or []:
        if isinstance(item, str):
            value = item.strip()
        elif isinstance(item, dict):
            value = str(item.get("title") or item.get("name") or "").strip()
        else:
            value = str(item or "").strip()
        if value and value not in result:
            result.append(value)
    return result


def _category_name(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("title") or value.get("name") or "")
    return str(value or "")


def _strip_html(text: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", text or "", flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _compose_search_query(query: str, tags: Iterable[str] | None) -> str:
    """Combine a keyword with tag filters using JM's ``+tag`` search syntax."""
    query = (query or "").strip()
    terms: list[str] = []
    seen: set[str] = set()
    if query:
        terms.append(query)
        seen.add(query.casefold())
    for tag in tags or ():
        cleaned = str(tag or "").strip()
        if not cleaned or cleaned.casefold() in seen:
            continue
        terms.append(f"+{cleaned}")
        seen.add(cleaned.casefold())
    return " ".join(terms)


def _query_tag_terms(query: str) -> list[str]:
    """Split a tag search query (``+同人 +短篇``) into individual tag names."""
    terms: list[str] = []
    for token in (query or "").split():
        token = token.strip().lstrip("+").strip()
        if token and token not in terms:
            terms.append(token)
    return terms


class JMService:
    """High level, UI-friendly facade over jmcomic."""

    def __init__(self, settings=None, proxy: ProxyResolver | None = None) -> None:
        ensure_dirs()
        self._local = threading.local()
        self._lock = threading.RLock()
        self._cookie_version = 0
        self._cookies: dict[str, str] = {}
        self._profile: UserProfile | None = None
        self._detail_cache: dict[str, tuple[float, AlbumDetail]] = {}
        self._search_cache: dict[tuple, tuple[float, SearchResult]] = {}
        self._ranking_cache: dict[str, tuple[float, list[AlbumSummary], int]] = {}
        self._latest_cache: dict[str, tuple[float, list[AlbumSummary], int]] = {}
        self._favorites_cache: dict[tuple, tuple[float, FavoritesPage]] = {}
        self._filter_options_cache: dict[str, Any] | None = None
        self._filter_options_cache_ts = 0.0
        self._filter_options_lock = threading.RLock()
        # Network route: the upstream jmcomic client captures proxies in its
        # postman when it is created, so the service owns the client list and
        # updates their route whenever the system/manual proxy changes.
        if settings is None:
            from .settings import Settings

            settings = Settings()
        self._settings = settings
        self._proxy = proxy or shared_resolver(settings)
        self._proxy_lock = threading.RLock()
        self._clients: list[tuple[str, Any]] = []
        self._domain_lock = threading.RLock()
        self._api_domains: list[str] = []
        self._html_domains: list[str] = []
        self._image_domains: list[str] = []
        self._jwt_token = ""
        try:
            self._proxy_config = self._proxy.config()
        except Exception:
            self._proxy_config = ProxyConfig(mode="system", source="系统")
        self._proxy_generation = self._proxy.generation
        self._remember_session = False
        # jmcomic captures DEFAULT_PROXIES at import time, which is correct for
        # a system proxy but not for an in-app manual proxy.  Seed it with the
        # resolver's answer so every upstream code path starts on the right
        # route (existing clients are updated by sync_proxy()).
        try:
            JmModuleConfig.DEFAULT_PROXIES = self._proxy_mapping()
        except Exception:
            pass
        self._init_domains()
        self._load_session()

    # ------------------------------------------------------------------
    # Session
    # ------------------------------------------------------------------
    def _load_session(self) -> None:
        try:
            if not SESSION_FILE.exists():
                return
            data = json.loads(SESSION_FILE.read_text(encoding="utf-8"))
            cookies = data.get("cookies") or {}
            if isinstance(cookies, dict) and cookies:
                self._cookies = {str(k): str(v) for k, v in cookies.items()}
                self._remember_session = True
                self._cookie_version += 1
            profile = data.get("profile") or {}
            if profile:
                self._profile = UserProfile(**{
                    key: profile.get(key, "")
                    for key in (
                        "uid", "username", "avatar_url", "album_favorites",
                        "level_name", "coin",
                    )
                })
            self._jwt_token = str(data.get("jwt_token") or "")
        except Exception:
            log.debug("failed to restore session", exc_info=True)

    def save_session(self) -> None:
        if not self._remember_session:
            return
        try:
            if not self._cookies:
                if SESSION_FILE.exists():
                    SESSION_FILE.unlink()
                return
            data = {
                "cookies": self._cookies,
                "profile": self._profile.__dict__ if self._profile else {},
                "jwt_token": self._jwt_token,
                "saved_at": int(time.time()),
            }
            SESSION_FILE.write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception:
            log.debug("failed to save session", exc_info=True)

    @property
    def cookies(self) -> dict[str, str]:
        with self._lock:
            return dict(self._cookies)

    @property
    def profile(self) -> UserProfile | None:
        with self._lock:
            return self._profile

    @profile.setter
    def profile(self, value: UserProfile | None) -> None:
        with self._lock:
            self._profile = value

    @property
    def is_logged_in(self) -> bool:
        return bool(self._cookies)

    def clear_session(self) -> None:
        with self._lock:
            self._cookies = {}
            self._profile = None
            self._jwt_token = ""
            self._remember_session = False
            self._cookie_version += 1
            self._favorites_cache.clear()
            self._detail_cache.clear()
        try:
            if SESSION_FILE.exists():
                SESSION_FILE.unlink()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Proxy (the system proxy may be enabled after the app started)
    # ------------------------------------------------------------------
    @property
    def proxy(self) -> ProxyResolver:
        return self._proxy

    def proxy_config(self) -> ProxyConfig:
        try:
            return self._proxy.config()
        except Exception:
            return self._proxy_config

    def proxy_summary(self) -> str:
        try:
            return self._proxy.describe()
        except Exception:
            return ""

    def _proxy_mapping(self) -> dict[str, str]:
        try:
            return self._proxy.mapping()
        except Exception:
            return {}

    # ------------------------------------------------------------------
    # JM domains (discovered by jm_domains and persisted in settings)
    # ------------------------------------------------------------------
    @staticmethod
    def _as_domain_list(value) -> list[str]:
        if isinstance(value, (list, tuple)):
            return [str(item or "").strip() for item in value if str(item or "").strip()]
        if isinstance(value, str):
            return [line.strip() for line in value.splitlines() if line.strip()]
        return []

    @staticmethod
    def _ordered_unique(values) -> list[str]:
        result: list[str] = []
        seen: set[str] = set()
        for value in values or ():
            text = str(value or "").strip().rstrip("/")
            if not text or text in seen:
                continue
            seen.add(text)
            result.append(text)
        return result

    def _init_domains(self) -> None:
        saved_api = self._as_domain_list(
            self._settings.get("jm_domain_api_list", [])
        )
        saved_html = self._as_domain_list(
            self._settings.get("jm_domain_html_list", [])
        )
        saved_image = str(self._settings.get("jm_domain_image", "") or "").strip()
        if saved_image:
            try:
                saved_image = str(
                    JmcomicText.parse_to_jm_domain(saved_image) or saved_image
                )
            except Exception:
                pass
        api_base = list(JmModuleConfig.DOMAIN_API_LIST or [])
        html_base = list(JmModuleConfig.DOMAIN_HTML_LIST or [])
        image_base = list(JmModuleConfig.DOMAIN_IMAGE_LIST or [])
        self._api_domains = self._ordered_unique(
            saved_api + api_base + list(FALLBACK_API_DOMAINS)
        )
        self._html_domains = self._ordered_unique(
            saved_html + html_base + list(FALLBACK_HTML_DOMAINS)
        )
        self._image_domains = self._ordered_unique(
            ([saved_image] if saved_image else []) + image_base
        )
        try:
            JmModuleConfig.DOMAIN_API_LIST = list(self._api_domains)
            JmModuleConfig.DOMAIN_HTML_LIST = list(self._html_domains)
            JmModuleConfig.DOMAIN_IMAGE_LIST = list(self._image_domains)
            # Keep the upstream client from replacing the saved order with a
            # bundled/remote list on every new client.
            JmModuleConfig.DOMAIN_API_UPDATED_LIST = list(self._api_domains)
        except Exception:
            log.debug("could not apply JM domain settings", exc_info=True)

    def _client_domain_list(self, impl: str) -> list[str]:
        if impl == "html":
            return list(self._html_domains)
        return list(self._api_domains)

    def _sync_client_domains(self) -> None:
        with self._proxy_lock:
            clients = list(self._clients)
        for impl, client in clients:
            try:
                client.set_domain_list(self._client_domain_list(impl))
            except Exception:
                log.debug("could not refresh client domains", exc_info=True)

    def domain_summary(self) -> dict[str, Any]:
        with self._domain_lock:
            return {
                "api": list(self._api_domains),
                "html": list(self._html_domains),
                "image": self._image_domains[0] if self._image_domains else "",
                "checked_at": float(
                    self._settings.get("jm_domains_checked_at", 0) or 0
                ),
                "saved_api": self._as_domain_list(
                    self._settings.get("jm_domain_api_list", [])
                ),
                "saved_html": self._as_domain_list(
                    self._settings.get("jm_domain_html_list", [])
                ),
            }

    def detect_jm_domains(self) -> DomainDetection:
        """Run a health check and persist/apply the working JM domains."""
        detection = detect_domains(self._settings, self._proxy_mapping())
        if not (detection.api or detection.html):
            # Network may not be ready yet (e.g. the user enables the system
            # proxy after launch).  Keep the previous configuration and do not
            # stamp the check time, so the next attempt can retry soon.
            log.warning("JM domain detection found no working domain")
            return detection
        with self._domain_lock:
            api = self._ordered_unique(
                list(detection.api)
                + list(self._api_domains)
                + list(FALLBACK_API_DOMAINS)
            )[:14]
            html = self._ordered_unique(
                list(detection.html)
                + list(self._html_domains)
                + list(FALLBACK_HTML_DOMAINS)
            )[:18]
            image = list(self._image_domains)
            if detection.image:
                try:
                    domain = str(
                        JmcomicText.parse_to_jm_domain(detection.image)
                        or detection.image
                    )
                except Exception:
                    domain = detection.image
                domain = domain.strip().strip("/")
                if domain:
                    image = self._ordered_unique([domain] + image)[:10]
            self._api_domains = api
            self._html_domains = html
            self._image_domains = image
            try:
                JmModuleConfig.DOMAIN_API_LIST = list(api)
                JmModuleConfig.DOMAIN_HTML_LIST = list(html)
                JmModuleConfig.DOMAIN_IMAGE_LIST = list(image)
                JmModuleConfig.DOMAIN_API_UPDATED_LIST = list(api)
            except Exception:
                log.debug("could not apply detected domains", exc_info=True)
            self._sync_client_domains()
            try:
                self._settings.update(
                    {
                        "jm_domain_api_list": list(api),
                        "jm_domain_html_list": list(html),
                        "jm_domain_image": image[0] if image else "",
                        "jm_domains_checked_at": detection.checked_at,
                    }
                )
            except Exception:
                log.debug("could not save detected domains", exc_info=True)
        return detection

    @staticmethod
    def _apply_client_proxy(client: Any, mapping: dict[str, str]) -> bool:
        """Point one jmcomic client at ``mapping`` (empty mapping = direct)."""
        postman = getattr(client, "postman", None)
        if postman is None:
            return False
        applied = False
        session = getattr(postman, "session", None)
        if session is not None:
            try:
                session.proxies = dict(mapping)
                applied = True
            except Exception:
                pass
        meta = getattr(postman, "meta_data", None)
        if isinstance(meta, dict):
            meta["proxies"] = dict(mapping)
            applied = True
        elif not applied:
            try:
                postman["proxies"] = dict(mapping)
                applied = True
            except Exception:
                pass
        return applied

    def sync_proxy(self, force: bool = False) -> bool:
        """Re-apply the effective proxy to jmcomic clients.

        ``curl_cffi`` reads ``postman.meta_data['proxies']`` on every request,
        so updating the existing clients switches them immediately without
        touching the download queue or the reader.
        """
        try:
            config = self._proxy.config(refresh=force)
            generation = self._proxy.generation
        except Exception:
            return False
        # Resolve the mapping before taking ``_proxy_lock``: ``_make_client``
        # takes the locks in the same (resolver -> clients) order.
        mapping = self._proxy_mapping()
        with self._proxy_lock:
            if generation == self._proxy_generation and not force:
                return False
            self._proxy_generation = generation
            self._proxy_config = config
            clients = list(self._clients)
        try:
            JmModuleConfig.DEFAULT_PROXIES = dict(mapping)
        except Exception:
            pass
        updated = 0
        for _impl, client in clients:
            try:
                if self._apply_client_proxy(client, mapping):
                    updated += 1
            except Exception:
                log.debug("could not refresh client proxy", exc_info=True)
        log.info(
            "JM proxy switched: %s (clients updated: %d)", config.describe(), updated
        )
        return True

    # ------------------------------------------------------------------
    # Clients
    # ------------------------------------------------------------------
    def _make_client(self, impl: str = "api"):
        option = JmOption.default()
        client = option.new_jm_client(
            impl=impl,
            proxies=self._proxy_mapping(),
            domain_list=self._client_domain_list(impl),
        )
        cookies = self.cookies
        if cookies:
            try:
                client["cookies"] = cookies
            except Exception:
                log.debug("could not attach cookies", exc_info=True)
        if impl == "api":
            try:
                if self._jwt_token:
                    client.jwt_token = self._jwt_token
                if self._profile is not None and self._profile.uid:
                    client._user_id = str(self._profile.uid)
            except Exception:
                log.debug("could not restore API identity", exc_info=True)
        try:
            with self._proxy_lock:
                self._clients.append((impl, client))
        except Exception:
            pass
        return client

    def client(self):
        """Return the calling thread's client, refreshed after login/logout."""
        self.sync_proxy()
        with self._lock:
            version = self._cookie_version
        client = getattr(self._local, "client", None)
        if client is None or getattr(self._local, "version", -1) != version:
            client = self._make_client()
            self._local.client = client
            self._local.version = version
        return client

    def _html_client(self):
        self.sync_proxy()
        client = getattr(self._local, "html_client", None)
        with self._lock:
            version = self._cookie_version
        if client is None or getattr(self._local, "html_version", -1) != version:
            client = self._make_client("html")
            self._local.html_client = client
            self._local.html_version = version
        return client

    def login(self, username: str, password: str, persist: bool = True) -> UserProfile:
        username = username.strip()
        if not username or not password:
            raise ValueError("请输入用户名和密码")
        client = self._make_client()
        try:
            resp = client.login(username, password)
            data = resp.res_data
        except Exception as exc:
            message = str(exc)
            if "401" in message or "密碼" in message or "密码" in message:
                raise RuntimeError("用户名或密码错误，请检查后重试") from exc
            if "驗證" in message or "验证" in message or "captcha" in message.lower():
                raise RuntimeError("登录需要人机验证，请稍后重试或前往网页端登录") from exc
            if "Connection" in type(exc).__name__ or "connect" in message.lower():
                raise RuntimeError("无法连接 JM 登录服务，请检查网络或代理") from exc
            raise RuntimeError("登录失败，请稍后重试") from exc
        if not isinstance(data, dict) or not data.get("uid"):
            raise RuntimeError("登录失败，请检查账号密码或稍后重试")

        cookies = client.get_meta_data("cookies") or {}
        if not isinstance(cookies, dict) or not cookies:
            raise RuntimeError("登录响应中没有有效会话，请稍后重试")
        profile = UserProfile(
            uid=str(data.get("uid", "")),
            username=str(data.get("username") or username),
            avatar_url=str(data.get("photo") or ""),
            album_favorites=_safe_int(data.get("album_favorites")),
            level_name=str(data.get("level_name") or ""),
            coin=_safe_int(data.get("coin")),
        )
        with self._lock:
            self._cookies = {str(k): str(v) for k, v in cookies.items()}
            self._profile = profile
            self._jwt_token = str(getattr(client, "jwt_token", "") or "")
            self._cookie_version += 1
            self._local.client = None
            self._favorites_cache.clear()
            self._detail_cache.clear()
        self._remember_session = bool(persist)
        if persist:
            self.save_session()
        else:
            try:
                if SESSION_FILE.exists():
                    SESSION_FILE.unlink()
            except Exception:
                pass
        return profile

    # ------------------------------------------------------------------
    # Covers / URL helpers
    # ------------------------------------------------------------------
    @staticmethod
    def cover_url(album_id: str, size: str = "_3x4") -> str:
        try:
            return JmcomicText.get_album_cover_url(album_id, size=size)
        except Exception:
            return f"https://cdn-msp2.18comic.vip/media/albums/{album_id}{size}.jpg"

    @classmethod
    def cover_candidates(cls, album_id: str, preferred: str = "") -> list[str]:
        result: list[str] = []
        if preferred and preferred.startswith("http"):
            result.append(preferred)
        domains = list(getattr(JmModuleConfig, "DOMAIN_IMAGE_LIST", []) or [])
        random.shuffle(domains)
        for domain in domains[:4]:
            result.append(f"https://{domain}/media/albums/{album_id}_3x4.jpg")
        result.append(f"https://cdn-msp2.18comic.vip/media/albums/{album_id}_3x4.jpg")
        result.append(f"https://cdn-msp2.18comic.vip/media/albums/{album_id}.jpg")
        # Keep order while removing duplicates
        return list(dict.fromkeys(result))

    # ------------------------------------------------------------------
    # Search / rankings / categories
    # ------------------------------------------------------------------
    def search(
        self,
        query: str,
        page: int = 1,
        *,
        search_type: int = 0,
        order_by: str = "mr",
        time_range: str = "a",
        category: str = "0",
        tags: Iterable[str] | None = None,
    ) -> SearchResult:
        query = (query or "").strip()
        tag_list = _clean_tags(tags)
        if not query and not tag_list:
            return SearchResult(page=page, query=query)
        effective_query = _compose_search_query(query, tag_list)
        effective_type = search_type if query else SEARCH_TYPE_TAG
        key = (effective_query, page, effective_type, order_by, time_range, category)
        cached = self._search_cache.get(key)
        if cached and time.monotonic() - cached[0] < 90:
            return cached[1]
        client = self.client()
        result = client.search(
            effective_query,
            page,
            effective_type,
            order_by,
            time_range,
            category,
            None,
        )
        if getattr(result, "is_single_album", False):
            album = result.single_album
            detail = self._detail_from_entity(album)
            self._detail_cache[detail.id] = (time.monotonic(), detail)
            search_result = SearchResult(
                albums=[detail.to_summary()],
                total=1,
                page=1,
                page_count=1,
                query=query,
                single_album_id=detail.id,
            )
        else:
            albums = [
                self._summary_from_info(aid, info)
                for aid, info in result.content
            ]
            # The mobile search API omits tags, while the HTML search page
            # still exposes them for every result.
            tags_by_id = self._search_tags(
                effective_query,
                page,
                effective_type,
                order_by,
                time_range,
                category,
            )
            if tags_by_id:
                for album in albums:
                    if not album.tags:
                        album.tags = tags_by_id.get(str(album.id), [])
            if effective_type == SEARCH_TYPE_TAG:
                # A tag search guarantees that every result belongs to the
                # searched tag(s), even when the upstream tag list is incomplete.
                required = tag_list or _query_tag_terms(effective_query)
                for album in albums:
                    for tag in reversed(required):
                        if tag not in album.tags:
                            album.tags.insert(0, tag)
            search_result = SearchResult(
                albums=albums,
                total=int(result.total or 0),
                page=page,
                page_count=max(1, int(result.page_count or 1)),
                query=query,
            )
        self._search_cache[key] = (time.monotonic(), search_result)
        return search_result

    def _search_tags(
        self,
        query: str,
        page: int,
        search_type: int,
        order_by: str,
        time_range: str,
        category: str,
    ) -> dict[str, list[str]]:
        """Read tags from the HTML search page, which the mobile API omits."""
        try:
            result = self._html_client().search(
                query, page, search_type, order_by, time_range, category, None
            )
        except Exception as exc:
            log.debug("search tag lookup failed: %s", exc)
            return {}
        tags_by_id: dict[str, list[str]] = {}
        for aid, info in getattr(result, "content", []) or []:
            tags = _clean_tags((info or {}).get("tags"))
            if tags:
                tags_by_id[str(aid)] = tags
        return tags_by_id

    def latest(self, limit: int = 10, *, force: bool = False) -> SearchResult:
        """Return the most recently updated works, with tags from the HTML page."""
        limit = max(1, int(limit))
        cache_key = f"latest:{limit}"
        cached = self._latest_cache.get(cache_key)
        if cached and not force and time.monotonic() - cached[0] < 60:
            return SearchResult(albums=cached[1], total=cached[2], page=1)
        client = self.client()
        result = client.categories_filter(
            1,
            JmMagicConstants.TIME_ALL,
            JmMagicConstants.CATEGORY_ALL,
            JmMagicConstants.ORDER_BY_LATEST,
        )
        albums = [
            self._summary_from_info(aid, info) for aid, info in result.content
        ][:limit]
        tags_by_id = self._category_tags(
            JmMagicConstants.TIME_ALL,
            JmMagicConstants.CATEGORY_ALL,
            JmMagicConstants.ORDER_BY_LATEST,
        )
        if tags_by_id:
            for album in albums:
                if not album.tags:
                    album.tags = tags_by_id.get(str(album.id), [])
        total = int(result.total or 0)
        self._latest_cache[cache_key] = (time.monotonic(), albums, total)
        return SearchResult(albums=albums, total=total, page=1)

    def _category_tags(
        self, time_range: str, category: str, order_by: str
    ) -> dict[str, list[str]]:
        """Read tags from an HTML category page, which the mobile API omits."""
        try:
            result = self._html_client().categories_filter(
                1, time_range, category, order_by
            )
        except Exception as exc:
            log.debug("category tag lookup failed: %s", exc)
            return {}
        tags_by_id: dict[str, list[str]] = {}
        for aid, info in getattr(result, "content", []) or []:
            tags = _clean_tags((info or {}).get("tags"))
            if tags:
                tags_by_id[str(aid)] = tags
        return tags_by_id

    def ranking(self, period: str = "m", page: int = 1, *, force: bool = False) -> SearchResult:
        """Official reading ranking: views for day/week/month/all."""
        cache_key = f"reading:{period}:{page}"
        cached = self._ranking_cache.get(cache_key)
        if cached and not force and time.monotonic() - cached[0] < 180:
            return SearchResult(albums=cached[1], total=cached[2], page=page)
        time_range = {
            "t": JmMagicConstants.TIME_TODAY,
            "w": JmMagicConstants.TIME_WEEK,
            "m": JmMagicConstants.TIME_MONTH,
            "a": JmMagicConstants.TIME_ALL,
        }.get(period, JmMagicConstants.TIME_MONTH)
        client = self.client()
        result = client.categories_filter(
            page,
            time_range,
            JmMagicConstants.CATEGORY_ALL,
            JmMagicConstants.ORDER_BY_VIEW,
        )
        albums = [
            self._summary_from_info(aid, info) for aid, info in result.content
        ]
        total = int(result.total or 0)
        self._ranking_cache[cache_key] = (time.monotonic(), albums, total)
        return SearchResult(albums=albums, total=total, page=page)

    def category(
        self,
        category: str,
        page: int = 1,
        *,
        order_by: str = "mr",
        time_range: str = "a",
    ) -> SearchResult:
        client = self.client()
        result = client.categories_filter(page, time_range, category, order_by)
        albums = [
            self._summary_from_info(aid, info) for aid, info in result.content
        ]
        return SearchResult(
            albums=albums,
            total=int(result.total or 0),
            page=page,
            page_count=max(1, int(result.page_count or 1)),
        )

    # ------------------------------------------------------------------
    # Home filter catalogue (types and tags fetched from JM)
    # ------------------------------------------------------------------
    @staticmethod
    def _fallback_filter_options() -> dict[str, Any]:
        types = []
        for category in CATEGORIES:
            category_id = str(category.get("id", ""))
            types.append(
                {
                    "id": category_id,
                    "name": str(category.get("name", "")),
                    "slug": (
                        "3D"
                        if category_id == "3d"
                        else str(category.get("api") or category_id or "0")
                    ),
                    "kind": (
                        "search"
                        if category_id in {"cosplay", "3d"}
                        else "slug"
                    ),
                    "total": 0,
                }
            )
        tags = list(_FALLBACK_FILTER_TAGS)
        return {
            "types": types,
            "tag_groups": [{"title": "常用标签", "tags": tags}],
            "tags": tags,
            "hot_tags": [],
            "source": "fallback",
            "fetched_at": time.time(),
        }

    def filter_options_cached(self) -> dict[str, Any]:
        """Return the last fetched catalogue without performing a request."""
        with self._filter_options_lock:
            if self._filter_options_cache is not None:
                return self._filter_options_cache
        return self._fallback_filter_options()

    def filter_options(self, *, force: bool = False) -> dict[str, Any]:
        """Fetch the JM type list and tag blocks for the home filter."""
        now = time.time()
        with self._filter_options_lock:
            cached = self._filter_options_cache
            if cached is not None and not force:
                ttl = 6 * 3600 if cached.get("source") == "api" else 5 * 60
                if now - self._filter_options_cache_ts < ttl:
                    return cached

        data = None
        try:
            data = self.client().get_categories()
        except Exception as exc:
            log.debug("filter catalogue request failed: %s", exc)

        types: list[dict[str, Any]] = []
        groups: list[dict[str, Any]] = []
        all_types = {"id": "0", "name": "全部", "slug": "0", "total": 0}
        if isinstance(data, dict):
            for category in data.get("categories", []) or []:
                if not isinstance(category, dict):
                    continue
                category_id = str(category.get("id", "") or "")
                name = str(category.get("name", "") or "").strip()
                slug = str(category.get("slug", "") or "").strip()
                # The upstream "0 / 最新A漫" entry means the unfiltered home.
                if not name or category_id == "0" or not slug:
                    continue
                types.append(
                    {
                        "id": category_id,
                        "name": name,
                        "slug": slug,
                        "kind": str(category.get("type") or "slug"),
                        "total": _safe_int(category.get("total_albums")),
                    }
                )
            for block in data.get("blocks", []) or []:
                if not isinstance(block, dict):
                    continue
                tags = _clean_tags(block.get("content") or [])
                if tags:
                    groups.append(
                        {
                            "title": str(block.get("title") or "标签").strip(),
                            "tags": tags,
                        }
                    )

        types_from_api = bool(types)
        groups_from_api = bool(groups)
        if not types:
            types = self._fallback_filter_options()["types"]

        hot_tags: list[str] = []
        if not groups:
            try:
                hot_tags = _clean_tags(self.client().hot_tags() or [])
            except Exception as exc:
                log.debug("hot tag request failed: %s", exc)
            if hot_tags:
                groups = [{"title": "热门标签", "tags": hot_tags}]
                groups_from_api = True
        if not groups:
            fallback = self._fallback_filter_options()
            groups = fallback["tag_groups"]

        tags: list[str] = []
        seen: set[str] = set()
        for group in groups:
            for tag in group.get("tags", []):
                key = tag.casefold()
                if key in seen:
                    continue
                seen.add(key)
                tags.append(tag)

        if types_from_api and groups_from_api:
            source = "api"
        elif not types_from_api and not groups_from_api:
            source = "fallback"
        else:
            source = "mixed"

        final_types = [all_types]
        seen_type_slugs: set[str] = {"0"}
        for item in types:
            slug = str(item.get("slug") or "").strip()
            if not slug or slug in seen_type_slugs:
                continue
            seen_type_slugs.add(slug)
            final_types.append(item)

        result = {
            "types": final_types,
            "tag_groups": groups,
            "tags": tags,
            "hot_tags": hot_tags,
            "source": source,
            "fetched_at": time.time(),
        }
        with self._filter_options_lock:
            self._filter_options_cache = result
            self._filter_options_cache_ts = result["fetched_at"]
        return result

    def filter_search(
        self,
        category: str = "0",
        tags: Iterable[str] | None = None,
        page: int = 1,
        *,
        order_by: str = "mr",
        time_range: str = "a",
    ) -> SearchResult:
        """Browse by a type and/or any number of tags.

        The mobile search endpoint ignores category filtering, so the HTML
        search endpoint is used when both a type and tags are selected.  It
        supports the same ``+tag`` query syntax as the search page.
        """
        tag_list = _clean_tags(tags)
        category = str(category or "0").strip()
        all_categories = category in ("", "0", "all")
        if not tag_list:
            if all_categories:
                return SearchResult(page=page)
            return self.category(
                category, page, order_by=order_by, time_range=time_range
            )
        if all_categories:
            return self.search(
                "",
                page,
                search_type=SEARCH_TYPE_TAG,
                order_by=order_by,
                time_range=time_range,
                tags=tag_list,
            )

        type_info = self._filter_type_info(category)
        # "Cosplay", "3D" and other API entries with type="search" are search
        # shortcuts rather than real category URL slugs.  Combining them with
        # tags works as a keyword search; real categories use the website's
        # category path (which honours the ``+tag`` query).
        search_kind = str(type_info.get("kind") or "slug") == "search"
        type_name = str(type_info.get("name") or "").strip()
        query = (
            _compose_search_query(type_name, tag_list)
            if search_kind
            else _compose_search_query("", tag_list)
        )
        search_category = "0" if search_kind else category
        cache_key = ("filter", category, tuple(tag_list), page, order_by, time_range)
        cached = self._search_cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < 90:
            return cached[1]

        result = self._html_client().search(
            query,
            page,
            SEARCH_TYPE_TAG,
            order_by,
            time_range,
            search_category,
            None,
        )
        if getattr(result, "is_single_album", False):
            album = result.single_album
            detail = self._detail_from_entity(album)
            self._detail_cache[detail.id] = (time.monotonic(), detail)
            search_result = SearchResult(
                albums=[detail.to_summary()],
                total=1,
                page=1,
                page_count=1,
                query=query,
                single_album_id=detail.id,
            )
        else:
            albums = [
                self._summary_from_info(aid, info)
                for aid, info in result.content
            ]
            search_result = SearchResult(
                albums=albums,
                total=int(result.total or 0),
                page=page,
                page_count=max(1, int(result.page_count or 1)),
                query=query,
            )
        self._search_cache[cache_key] = (time.monotonic(), search_result)
        return search_result

    def _filter_type_info(self, slug: str) -> dict[str, Any]:
        with self._filter_options_lock:
            cached = self._filter_options_cache
        if cached is None:
            cached = self.filter_options_cached()
        for item in cached.get("types", []) if isinstance(cached, dict) else []:
            if str(item.get("slug") or "") == str(slug):
                return item
        return {}

    # ------------------------------------------------------------------
    # Album details
    # ------------------------------------------------------------------
    def album_detail(self, album_id: str, *, force: bool = False) -> AlbumDetail:
        album_id = str(album_id)
        cached = self._detail_cache.get(album_id)
        if cached and not force and time.monotonic() - cached[0] < 600:
            return cached[1]
        error: Exception | None = None
        try:
            album = self.client().get_album_detail(album_id)
            detail = self._detail_from_entity(album)
        except Exception as exc:
            error = exc
            # Some albums are only available through the HTML client.
            try:
                album = self._html_client().get_album_detail(album_id)
                detail = self._detail_from_entity(album)
            except Exception:
                raise error
        self._detail_cache[album_id] = (time.monotonic(), detail)
        return detail

    def quick_detail(self, album_id: str) -> AlbumDetail:
        """Short cache lookup used by hero cards without forcing network."""
        cached = self._detail_cache.get(str(album_id))
        return cached[1] if cached else AlbumDetail(id=str(album_id), title="")

    @staticmethod
    def _photo_page_count(photo) -> int:
        try:
            return int(len(photo))
        except Exception:
            return 0

    def photo_detail(self, photo_id: str, *, fetch_album: bool = False):
        """Fetch a chapter, falling back to the HTML client when the API lacks it.

        Besides outright errors, the mobile API sometimes returns a valid photo
        object with an empty page list (its ``/chapter`` payload can carry
        ``"images": []``).  That is a miss too: without this check the reader
        reports "该章节没有可阅读的图片" even though the HTML photo page lists
        every page.
        """
        photo = None
        api_error: Exception | None = None
        try:
            photo = self.client().get_photo_detail(
                photo_id, fetch_album=fetch_album
            )
        except Exception as exc:
            api_error = exc
        if photo is not None and self._photo_page_count(photo) > 0:
            return photo

        try:
            fallback = self._html_client().get_photo_detail(
                photo_id, fetch_album=fetch_album
            )
        except Exception:
            if photo is not None:
                return photo
            if api_error is not None:
                raise api_error
            raise

        fallback_pages = self._photo_page_count(fallback)
        if fallback_pages > 0:
            if photo is not None:
                log.info(
                    "photo %s: API client listed 0 pages, HTML client supplied %d",
                    photo_id,
                    fallback_pages,
                )
            return fallback
        if photo is not None:
            return photo
        if api_error is not None:
            raise api_error
        return fallback

    # ------------------------------------------------------------------
    # Account: check-in, watch history, comments, favourites
    # ------------------------------------------------------------------
    def _require_login(self) -> None:
        if not self.is_logged_in:
            raise RuntimeError("请先登录 JM 账号")

    @staticmethod
    def _response_message(resp, default: str) -> str:
        data = getattr(resp, "res_data", None)
        if hasattr(data, "get"):
            for key in ("msg", "message", "error"):
                value = data.get(key)
                if value:
                    return str(value)
        for key in ("msg", "message"):
            value = getattr(resp, key, None)
            if value:
                return str(value)
        return default

    def daily_checkin(self, date: str | None = None) -> CheckinResult:
        """Run the daily account check-in (API client preferred)."""
        self._require_login()
        profile = self.profile
        uid = str(
            (profile.uid if profile else "")
            or getattr(self.client(), "_user_id", "")
            or ""
        )
        api_error: Exception | None = None
        try:
            if not uid:
                raise RuntimeError("无法读取账号 UID，请重新登录 JM")
            resp = self.client().daily_checkin(user_id=uid, date=date)
        except Exception as exc:
            api_error = exc
            if date is not None:
                raise
            # The HTML endpoint is a useful fallback when the app API fails.
            try:
                resp = self._html_client().daily_checkin()
            except Exception:
                raise api_error
        code = int(getattr(resp, "code", -1))
        message = str(getattr(resp, "msg", "") or "")
        if code == 0:
            result = CheckinResult("checked_in", 0, message or "签到成功")
        elif code == 1:
            result = CheckinResult(
                "already_checked_in", 1, message or "今日已签到"
            )
        else:
            raise RuntimeError(message or "签到失败，请稍后重试")
        if date is None:
            try:
                self._settings.update(
                    {
                        "jm_last_checkin_date": time.strftime("%Y-%m-%d"),
                        "jm_last_checkin_status": result.status,
                    }
                )
            except Exception:
                pass
        log.info("daily check-in: %s (%s)", result.status, result.message)
        return result

    def _watch_page(self, page: int):
        try:
            return self.client().watch_list(page=page)
        except Exception as api_error:
            username = ""
            profile = self.profile
            if profile is not None:
                username = profile.username or ""
            try:
                return self._html_client().watch_list(
                    page=page, username=username
                )
            except Exception:
                raise api_error

    def _watch_summary(self, aid: Any, info: dict) -> AlbumSummary:
        info = dict(info or {})
        if not info.get("image"):
            info["image"] = self.cover_url(str(aid))
        tags = info.get("tags")
        if isinstance(tags, str) and tags.strip():
            info["tags"] = [
                part
                for part in re.split(r"[,，/\s]+", tags)
                if part.strip()
            ]
        return self._summary_from_info(aid, info)

    def watch_history(self, *, max_pages: int = 50) -> dict:
        """Return the account's watch history as album summaries."""
        self._require_login()
        albums: list[AlbumSummary] = []
        seen: set[str] = set()
        total = 0
        page = 1
        page_count = 1
        while page <= max_pages:
            result = self._watch_page(page)
            items = getattr(result, "content", None)
            if items is None:
                items = [
                    (aid, {"name": title}) for aid, title in result
                ]
            for aid, info in items:
                key = str(aid)
                if key in seen:
                    continue
                seen.add(key)
                albums.append(self._watch_summary(aid, info or {}))
            total = max(total, int(getattr(result, "total", 0) or 0))
            page_count = max(1, int(getattr(result, "page_count", 1) or 1))
            if page >= page_count or not items:
                break
            page += 1
        return {
            "albums": albums,
            "total": total or len(albums),
            "pages": page,
            "page_count": page_count,
        }

    def sync_account_history(self, store) -> dict:
        """Merge account watch history into the local reading history."""
        self._require_login()
        data = self.watch_history()
        stats = store.merge_account(data["albums"])
        stats.update(
            {
                "total": int(data.get("total", 0)),
                "albums": len(data.get("albums", [])),
            }
        )
        try:
            self._settings.set("jm_history_last_sync_at", time.time())
        except Exception:
            pass
        return stats

    def _album_comment_page(self, album_id: str, page: int):
        album_id = str(album_id)
        api_error: Exception | None = None
        result = None
        try:
            result = self.client().album_pagination(album_id, page=page)
        except Exception as exc:
            api_error = exc
        if result is not None and len(result) > 0:
            return result
        try:
            html_result = self._html_client().album_pagination(
                album_id, page=page
            )
        except Exception:
            if result is not None:
                return result
            if api_error is not None:
                raise api_error
            raise
        if len(html_result) > 0 or result is None:
            return html_result
        return result

    def _comment_from_entity(self, entity) -> AlbumComment:
        def _id(value) -> str:
            text = str(value or "").strip()
            return "" if text in ("", "0", "None") else text

        replies = [
            self._comment_from_entity(reply)
            for reply in (getattr(entity, "replies", None) or [])
        ]
        return AlbumComment(
            comment_id=_id(getattr(entity, "comment_id", "")),
            album_id=_id(getattr(entity, "album_id", "")),
            user_id=_id(getattr(entity, "user_id", "")),
            parent_comment_id=_id(getattr(entity, "parent_comment_id", "")),
            content=str(getattr(entity, "content", "") or ""),
            username=str(getattr(entity, "username", "") or ""),
            nickname=str(getattr(entity, "nickname", "") or ""),
            is_spoiler=bool(getattr(entity, "is_spoiler", False)),
            created_at=getattr(entity, "created_at", None),
            likes=getattr(entity, "likes", None),
            replies=replies,
        )

    def album_comments(self, album_id: str, page: int = 1) -> CommentPage:
        album_id = str(album_id)
        page = max(1, int(page or 1))
        result = self._album_comment_page(album_id, page)
        items = getattr(result, "content", None)
        if items is None:
            items = list(result)
        comments = [self._comment_from_entity(item) for item in items]
        total = getattr(result, "total", None)
        page_count = getattr(result, "page_count", None)
        comment_count = getattr(result, "comment_count", None)
        if total is None:
            total = comment_count if comment_count is not None else len(comments)
        return CommentPage(
            comments=comments,
            total=int(total or 0),
            page=int(getattr(result, "page_number", None) or page),
            page_count=max(1, int(page_count or 1)),
            comment_count=int(comment_count or 0),
        )

    def post_comment(
        self,
        album_id: str,
        content: str,
        comment_id: str | None = None,
    ) -> dict:
        self._require_login()
        text = str(content or "").strip()
        if not text:
            raise ValueError("评论内容不能为空")
        if len(text) > 500:
            raise ValueError("评论内容过长（最多 500 字）")
        resp = self.client().album_comment(
            str(album_id), text, comment_id=comment_id
        )
        message = self._response_message(resp, "评论已发表")
        cid = str(getattr(resp, "cid", "") or "")
        self._detail_cache.pop(str(album_id), None)
        return {"cid": cid, "message": message}

    def delete_comment(
        self, comment_id: str, album_id: str | None = None
    ) -> dict:
        self._require_login()
        comment_id = str(comment_id or "").strip()
        if not comment_id:
            raise ValueError("评论 ID 为空")
        resp = self.client().delete_comment(comment_id, album_id=album_id)
        message = self._response_message(resp, "评论已删除")
        if album_id:
            self._detail_cache.pop(str(album_id), None)
        return {"message": message}

    def add_favorite_album(self, album_id: str) -> str:
        self._require_login()
        resp = self.client().add_favorite_album(str(album_id))
        self._favorites_cache.clear()
        self._detail_cache.pop(str(album_id), None)
        return self._response_message(resp, "已加入账号收藏夹")

    def remove_favorite_album(self, album_id: str) -> str:
        self._require_login()
        resp = self.client().delete_favorite_album(str(album_id))
        self._favorites_cache.clear()
        self._detail_cache.pop(str(album_id), None)
        return self._response_message(resp, "已从账号收藏夹移除")

    def account_favorites_all(
        self, *, max_pages: int = 50, order_by: str = "mr"
    ) -> tuple[list[AlbumSummary], list[FavoriteFolder], bool]:
        self._require_login()
        albums: list[AlbumSummary] = []
        folders: list[FavoriteFolder] = []
        seen: set[str] = set()
        page = 1
        page_count = 1
        complete = True
        while page <= max_pages:
            result = self.favorites("0", page, order_by, force=True)
            if page == 1:
                folders = list(result.folders)
            for album in result.albums:
                if album.id in seen:
                    continue
                seen.add(album.id)
                albums.append(album)
            page_count = max(1, int(result.page_count or 1))
            if page >= page_count or not result.albums:
                break
            page += 1
        else:
            complete = False
        if page_count > max_pages:
            complete = False
        return albums, folders, complete

    def sync_account_favorites(self, store, *, push: bool = True) -> dict:
        """Two-way sync between the account favourites and the local store."""
        self._require_login()
        albums, folders, complete = self.account_favorites_all()
        stats = store.sync_account(albums, remove_missing=complete)
        pushed = failed = 0
        errors: list[str] = []
        if push and complete:
            for entry in store.local_only():
                try:
                    self.client().add_favorite_album(str(entry.album_id))
                    store.mark_in_account(entry.album_id, True)
                    pushed += 1
                except Exception as exc:
                    failed += 1
                    if len(errors) < 5:
                        errors.append(f"JM{entry.album_id}: {exc}")
        self._favorites_cache.clear()
        self._detail_cache.clear()
        if self._profile is not None:
            self._profile.album_favorites = len(albums)
            try:
                self.save_session()
            except Exception:
                pass
        stats.update(
            {
                "account_total": len(albums),
                "folder_count": len(folders),
                "pushed": pushed,
                "failed": failed,
                "errors": errors,
            }
        )
        try:
            self._settings.set("jm_favorites_last_sync_at", time.time())
        except Exception:
            pass
        return stats

    # ------------------------------------------------------------------
    # Favorites
    # ------------------------------------------------------------------
    def favorites(
        self,
        folder_id: str = "0",
        page: int = 1,
        order_by: str = "mr",
        *,
        force: bool = False,
    ) -> FavoritesPage:
        if not self.is_logged_in:
            raise RuntimeError("请先登录 JM 账号")
        key = (str(folder_id), int(page), order_by)
        cached = self._favorites_cache.get(key)
        if cached and not force and time.monotonic() - cached[0] < 60:
            return cached[1]
        raw = self.client().favorite_folder(
            page=page, order_by=order_by, folder_id=str(folder_id)
        )
        folders: list[FavoriteFolder] = []
        for item in getattr(raw, "folder_list", []) or []:
            try:
                fid = str(item["FID"])
                name = str(item.get("name") or f"收藏夹 {fid}")
                folders.append(FavoriteFolder(id=fid, name=name))
            except Exception:
                continue
        albums = [
            self._summary_from_info(aid, info) for aid, info in raw.content
        ]
        result = FavoritesPage(
            albums=albums,
            folders=folders,
            total=int(raw.total or 0),
            page=page,
            page_count=max(1, int(raw.page_count or 1)),
        )
        self._favorites_cache[key] = (time.monotonic(), result)
        return result

    # ------------------------------------------------------------------
    # Ranking disk cache (instant home page while refreshing)
    # ------------------------------------------------------------------
    @staticmethod
    def save_ranking_cache(period: str, albums: list[AlbumSummary], total: int) -> None:
        try:
            payload = {
                "period": period,
                "total": total,
                "saved_at": int(time.time()),
                "albums": [
                    {
                        "id": a.id,
                        "title": a.title,
                        "author": a.author,
                        "tags": a.tags,
                        "category": a.category,
                        "cover_url": a.cover_url,
                    }
                    for a in albums
                ],
            }
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            RANKING_CACHE_FILE.write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )
        except Exception:
            pass

    @staticmethod
    def load_ranking_cache(period: str) -> SearchResult | None:
        try:
            if not RANKING_CACHE_FILE.exists():
                return None
            payload = json.loads(RANKING_CACHE_FILE.read_text(encoding="utf-8"))
            if payload.get("period") != period:
                return None
            albums = [
                AlbumSummary(
                    id=str(item.get("id", "")),
                    title=str(item.get("title", "")),
                    author=str(item.get("author", "")),
                    tags=_clean_tags(item.get("tags")),
                    category=str(item.get("category", "")),
                    cover_url=str(item.get("cover_url", "")),
                )
                for item in payload.get("albums", [])
            ]
            return SearchResult(
                albums=albums, total=int(payload.get("total", 0)), page=1
            )
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Converters
    # ------------------------------------------------------------------
    def _summary_from_info(self, aid: Any, info: dict) -> AlbumSummary:
        info = dict(info or {})
        category = _category_name(info.get("category"))
        sub = _category_name(info.get("category_sub"))
        raw_author = info.get("author") or info.get("authors") or ""
        if isinstance(raw_author, (list, tuple)):
            author = ", ".join(
                str(item).strip() for item in raw_author if str(item).strip()
            )
        else:
            author = str(raw_author)
        return AlbumSummary(
            id=str(aid),
            title=str(info.get("name") or info.get("title") or f"JM {aid}"),
            author=author,
            tags=_clean_tags(info.get("tags")),
            category=category,
            category_sub=sub,
            cover_url=str(info.get("image") or ""),
            likes=_safe_int(info.get("likes") or info.get("liked")),
            is_favorite=bool(info.get("is_favorite")),
            update_at=str(info.get("update_at") or info.get("adddate") or ""),
            raw=info,
        )

    def _detail_from_entity(self, album: Any) -> AlbumDetail:
        chapters = [
            ChapterInfo(
                photo_id=str(pid),
                index=_safe_int(pindex),
                name=str(pname or ""),
            )
            for pid, pindex, pname in (getattr(album, "episode_list", []) or [])
        ]
        chapters.sort(key=lambda c: c.index)
        tags = _clean_tags(getattr(album, "tags", []))
        authors = _clean_tags(getattr(album, "authors", []))
        author = str(getattr(album, "author", "") or "")
        if author and author not in authors:
            authors.insert(0, author)
        description = _strip_html(str(getattr(album, "description", "") or ""))
        return AlbumDetail(
            id=str(album.id),
            title=str(album.name or f"JM {album.id}"),
            author=author,
            authors=authors,
            tags=tags,
            description=description,
            page_count=_safe_int(getattr(album, "page_count", 0)),
            likes=str(getattr(album, "likes", "") or ""),
            views=str(getattr(album, "views", "") or ""),
            pub_date=str(getattr(album, "pub_date", "") or ""),
            update_date=str(getattr(album, "update_date", "") or ""),
            chapters=chapters,
            cover_url=self.cover_url(str(album.id)),
            is_favorite=bool(getattr(album, "is_favorite", False)),
            comment_count=_safe_int(getattr(album, "comment_count", 0)),
        )


def _safe_int(value: Any) -> int:
    try:
        return int(float(str(value)))
    except Exception:
        return 0
