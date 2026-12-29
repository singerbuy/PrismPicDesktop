"""hentai-cosplay-xxx.com adapter (HTML list + multi-image detail).

Ported from the HentaiCosplay browser rule: `/search/` is the newest list,
pagination is `/page/N/`, keyword search uses `/search/keyword/{word}/`, and
each `/image/{slug}/` page contains the full-size gallery in
`a[data-modal-gallery-image-item][href]`.
"""
from __future__ import annotations

import re
from collections import OrderedDict
from dataclasses import replace
from urllib.parse import quote, unquote, urlsplit

from bs4 import BeautifulSoup

from ..errors import CapabilityUnavailable, NetworkError
from ..models import Capabilities, GalleryImage, GalleryPage, GalleryPost, SearchQuery
from .base import SiteAdapter, absolute_url, ext_from_url

BASE = "https://hentai-cosplay-xxx.com"
WIDTH = 1280
HEIGHT = 1707
PAGE_SIZE = 32
_SIZE_RE = re.compile(r"/p=[^/]+/")
_SLUG_RE = re.compile(r"^/image/([^/]+)/?$")

# Rank aliases accepted by the shared top search box, matching the TS rule.
_RANKS: dict[str, str] = {
    "最新": "/search/",
    "new": "/search/",
    "latest": "/search/",
    "最近浏览": "/recently/",
    "recent": "/recently/",
    "recently": "/recently/",
    "排行": "/ranking/",
    "rank": "/ranking/",
    "ranking": "/ranking/",
    "下载榜": "/ranking-download/",
    "download": "/ranking-download/",
    "dl": "/ranking-download/",
    "喜欢榜": "/ranking-like/",
    "like": "/ranking-like/",
    "likes": "/ranking-like/",
    "收藏榜": "/ranking-bookmark/",
    "bookmark": "/ranking-bookmark/",
    "fav": "/ranking-bookmark/",
}


def _thumb_of(url: str, size: str = "p=700") -> str:
    with_size = _SIZE_RE.sub(f"/{size}/", url or "")
    if with_size != url:
        return with_size
    return re.sub(r"/([^/]+)$", f"/{size}/\\1", url or "")


def _list_url(page: int, tags: str) -> str:
    suffix = f"page/{page}/" if page > 1 else ""
    tokens = (tags or "").strip().split()
    if tokens:
        paths = [_RANKS.get(token.lower()) for token in tokens]
        if all(paths):
            return f"{BASE}{paths[-1]}{suffix}"
        keyword = (tags or "").strip()
        return f"{BASE}/search/keyword/{quote(keyword, safe='')}/{suffix}"
    return f"{BASE}/search/{suffix}"


class HentaiCosplayAdapter(SiteAdapter):
    id = "hentaicosplay"
    name = "Hentai Cosplay"
    base_url = BASE
    capabilities = Capabilities(
        rating_filters=("safe", "all"),
        detail=True,
        max_page=0,
        tag_suggest=False,
    )

    def __init__(self, http, settings=None) -> None:
        super().__init__(http, settings)
        self.name = "Hentai Cosplay"
        self.base_url = BASE
        self._detail_cache: OrderedDict[str, GalleryPost] = OrderedDict()

    # -- list ------------------------------------------------------------
    def search(self, query: SearchQuery) -> GalleryPage:
        page = max(1, int(query.page))
        tags = self.normalize_tags(query.tags)
        url = _list_url(page, tags)
        try:
            html = self.http.get_text(
                self.id,
                url,
                referer=self.referer,
                timeout=(8.0, 28.0),
            )
        except NetworkError as exc:
            raise CapabilityUnavailable(f"Hentai Cosplay 列表加载失败：{exc}") from exc
        soup = BeautifulSoup(html, "lxml")
        posts: list[GalleryPost] = []
        for card in soup.select(".image-list-item"):
            anchor = card.select_one('a[href^="/image/"]')
            image = card.find("img")
            if anchor is None or image is None:
                continue
            href = str(anchor.get("href") or "").strip()
            match = _SLUG_RE.match(urlsplit(href).path)
            if match is None:
                continue
            slug = unquote(match.group(1))
            raw = str(image.get("data-src") or image.get("src") or "").strip()
            if not raw:
                continue
            preview = _thumb_of(absolute_url(BASE, raw), "p=700")
            title_node = card.select_one(".image-list-item-title")
            title = title_node.get_text(" ", strip=True) if title_node else ""
            posts.append(
                GalleryPost(
                    site=self.id,
                    id=slug,
                    title=title,
                    preview_url=preview,
                    sample_url=preview,
                    file_url="",
                    width=WIDTH,
                    height=HEIGHT,
                    file_ext=ext_from_url(preview, "webp"),
                    tags=(),
                    rating="e",
                    page_url=absolute_url(BASE, href),
                    images=(),
                )
            )
        return GalleryPage(
            posts=tuple(posts),
            page=page,
            has_more=len(posts) >= PAGE_SIZE,
            total=0,
        )

    # -- detail ----------------------------------------------------------
    def detail(self, post: GalleryPost) -> GalleryPost:
        slug = unquote(str(post.id or ""))
        if not slug:
            return post
        cached = self._detail_cache.get(slug)
        if cached is not None:
            self._detail_cache.move_to_end(slug)
            return replace(post, title=cached.title or post.title,
                           file_url=cached.file_url or post.file_url,
                           sample_url=cached.sample_url or post.sample_url,
                           tags=cached.tags or post.tags,
                           images=cached.images or post.images)
        url = f"{BASE}/image/{quote(slug, safe='')}/"
        try:
            html = self.http.get_text(
                self.id, url, referer=self.referer, timeout=(8.0, 28.0)
            )
        except NetworkError as exc:
            raise CapabilityUnavailable(f"Hentai Cosplay 详情加载失败：{exc}") from exc
        soup = BeautifulSoup(html, "lxml")
        images: list[GalleryImage] = []
        seen: set[str] = set()
        for anchor in soup.select("a[data-modal-gallery-image-item][href]"):
            file_url = absolute_url(BASE, str(anchor.get("href") or ""))
            if not file_url or file_url in seen:
                continue
            seen.add(file_url)
            inner = anchor.find("img")
            inner_src = str(inner.get("src") or "").strip() if inner else ""
            preview = absolute_url(BASE, inner_src) if inner_src else _thumb_of(file_url, "p=700")
            images.append(
                GalleryImage(
                    preview_url=preview,
                    sample_url=preview,
                    file_url=file_url,
                    width=WIDTH,
                    height=HEIGHT,
                    file_ext=ext_from_url(file_url, "webp"),
                    media_type="image",
                )
            )
        if not images:
            return post
        title_node = soup.select_one("#title h2")
        meta = soup.find("meta", attrs={"property": "og:title"})
        title = (title_node.get_text(" ", strip=True) if title_node else "").strip()
        if not title and meta is not None:
            title = str(meta.get("content") or "").strip()
        if not title and soup.title is not None:
            title = soup.title.get_text(" ", strip=True)
        tags = list(
            dict.fromkeys(
                node.get_text(" ", strip=True)
                for node in soup.select('#detail_tag a[href*="/search/tag/"]')
                if node.get_text(" ", strip=True)
            )
        )
        first = images[0]
        resolved = replace(
            post,
            title=title or post.title,
            preview_url=post.preview_url or first.preview_url,
            sample_url=first.preview_url,
            file_url=first.file_url,
            tags=tuple(tags),
            images=tuple(images),
        )
        self._detail_cache[slug] = resolved
        if len(self._detail_cache) > 64:
            self._detail_cache.popitem(last=False)
        return resolved
