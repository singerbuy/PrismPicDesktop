"""Gallery service facade used by the page and the viewer."""
from __future__ import annotations

import threading
import time
from collections import OrderedDict

from PySide6.QtCore import QThreadPool

from ..config import GALLERY_MEDIA_DIR
from .adapters.base import SiteAdapter
from .adapters.cosplaytele import CosplayteleAdapter
from .adapters.gynodiversity import GynodiversityAdapter
from .adapters.hentaicosplay import HentaiCosplayAdapter
from .adapters.misskon import MisskonAdapter
from .cookies import GalleryCookieStore
from .downloads import GalleryDownloadManager
from .http import HttpClient
from .media_cache import GalleryMediaCache
from .models import GalleryPage, GalleryPost, SearchQuery
from .proxy import ProxyConfig, shared_resolver
from .registry import SiteRegistry
from .tags_cn import shared_tag_store
from .thumbs import ThumbnailLoader
from .upstream import UpstreamService


class GalleryService:
    def __init__(self, settings) -> None:
        self.settings = settings
        self.cookies = GalleryCookieStore()
        # One resolver is shared by every network stack in the process so a
        # proxy enabled/disabled after launch is observed consistently.
        self.proxy = shared_resolver(settings)
        self.http = HttpClient(self.cookies, settings, self.proxy)
        self.registry = SiteRegistry(self.http, settings)
        # Sites with their own top-level module are not listed in the generic
        # gallery, but still live in the same registry so verification,
        # cookies, thumbnails and downloads can reuse the gallery stack.
        self._aux_adapters: dict[str, SiteAdapter] = {
            GynodiversityAdapter.id: GynodiversityAdapter(self.http, settings),
            CosplayteleAdapter.id: CosplayteleAdapter(self.http, settings),
            HentaiCosplayAdapter.id: HentaiCosplayAdapter(self.http, settings),
            MisskonAdapter.id: MisskonAdapter(self.http, settings),
        }
        self.thumbs = ThumbnailLoader(self.http, settings)
        self.media_cache = GalleryMediaCache(settings, GALLERY_MEDIA_DIR)
        self.tags = shared_tag_store(settings)
        self.upstream = UpstreamService(self)
        self.downloads = GalleryDownloadManager(self)
        self._cache_lock = threading.Lock()
        self._page_cache: "OrderedDict[tuple, tuple[float, GalleryPage]]" = OrderedDict()
        self._detail_cache: "OrderedDict[tuple, tuple[float, GalleryPost]]" = OrderedDict()
        # A dedicated pool keeps gallery work independent from JM page loads.
        self.pool = QThreadPool()
        self.pool.setMaxThreadCount(4)

    # -- sites -----------------------------------------------------------
    def sites(self) -> list[SiteAdapter]:
        return self.registry.sites()

    def adapter(self, site_id: str) -> SiteAdapter:
        auxiliary = self._aux_adapters.get(str(site_id or ""))
        if auxiliary is not None:
            return auxiliary
        return self.registry.get(site_id)

    # -- requests (blocking; call from a worker) --------------------------
    def fetch(self, site_id: str, mode: str, query: SearchQuery) -> GalleryPage:
        key = (
            site_id,
            mode,
            query.tags,
            query.page,
            query.rating,
            query.sort,
            query.period,
            query.view,
            tuple(query.requires),
            query.size,
            query.seed,
        )
        cached = self._cache_get(self._page_cache, key, "gallery_page_cache_ttl", 90)
        if cached is not None:
            return cached
        adapter = self.adapter(site_id)
        if mode == "popular":
            page = adapter.popular(query)
        else:
            page = adapter.search(query)
        self._cache_put(self._page_cache, key, page, 96)
        return page

    def detail(self, site_id: str, post: GalleryPost) -> GalleryPost:
        key = (site_id, post.key)
        cached = self._cache_get(
            self._detail_cache, key, "gallery_detail_cache_ttl", 300
        )
        if cached is not None:
            return cached
        adapter = self.adapter(site_id)
        detailed = adapter.detail(post)
        self._cache_put(self._detail_cache, key, detailed, 256)
        return detailed

    def _cache_get(self, cache, key, setting: str, default: int):
        try:
            ttl = max(0, int(self.settings.get(setting, default) or default))
        except Exception:
            ttl = default
        if ttl <= 0:
            return None
        with self._cache_lock:
            entry = cache.get(key)
            if entry is None:
                return None
            created, value = entry
            if time.monotonic() - created > ttl:
                cache.pop(key, None)
                return None
            cache.move_to_end(key)
            return value

    def _cache_put(self, cache, key, value, limit: int) -> None:
        with self._cache_lock:
            cache[key] = (time.monotonic(), value)
            cache.move_to_end(key)
            while len(cache) > limit:
                cache.popitem(last=False)

    def suggest_tags(self, site_id: str, prefix: str, limit: int = 10) -> list[str]:
        try:
            return self.adapter(site_id).suggest_tags(prefix, limit)
        except Exception:
            return []

    def proxy_description(self) -> str:
        return self.http.route_description()

    def sync_proxy(self, config: ProxyConfig | None = None) -> bool:
        """Propagate a proxy change to the gallery HTTP stack immediately."""
        changed = self.http.sync_proxy(config)
        if changed:
            # Listings fetched over the old route may be empty or incomplete
            # (e.g. blocked while direct); do not serve them after a switch.
            with self._cache_lock:
                self._page_cache.clear()
        return changed

    def open_verification(self, site_id: str, parent=None, start_url: str = "") -> bool:
        from .browser import open_verification

        return open_verification(self, site_id, parent, start_url=start_url)

    # -- lifecycle -------------------------------------------------------
    def shutdown(self) -> None:
        try:
            self.downloads.shutdown()
        except Exception:
            pass
        try:
            self.pool.clear()
            self.pool.waitForDone(1500)
        except Exception:
            pass
        try:
            self.thumbs.shutdown()
        except Exception:
            pass
        try:
            self.media_cache.trim()
        except Exception:
            pass
        try:
            self.http.close()
        except Exception:
            pass
