"""uhdpaper.com adapter.

The listing has no page number; it is a Blogger cursor feed linked by
``a.blog-pager-older-link``.  The adapter keeps the cursor internally and
fetches forward until the requested page is reached.  Image hosts require the
site Referer header, which HttpClient supplies.
"""
from __future__ import annotations

import re
from urllib.parse import quote_plus, urljoin

from bs4 import BeautifulSoup

from ..errors import NetworkError
from ..models import Capabilities, GalleryPage, GalleryPost, SearchQuery
from .base import SiteAdapter, absolute_url

BASE = "https://www.uhdpaper.com"
_TAG_RE = re.compile(r"-thumb\.(?:jpe?g|png|webp)$", re.IGNORECASE)


class UhdpaperAdapter(SiteAdapter):
    id = "uhdpaper"
    name = "UHD Paper"
    base_url = BASE
    capabilities = Capabilities(
        rating_filters=("safe", "all"),
        detail=False,
        max_page=0,
        tag_suggest=False,
    )

    def __init__(self, http, settings=None, *, site: str = "uhdpaper") -> None:
        super().__init__(http, settings, site_id=site)
        self.name = "UHD Paper"
        self.base_url = BASE
        self._cursor_url: str | None = None
        self._cursor_page = 1
        self._seen: set[str] = set()
        self._query_key = ""

    def search(self, query: SearchQuery) -> GalleryPage:
        page = max(1, int(query.page))
        tags = self.normalize_tags(query.tags)
        key = tags
        if page <= 1 or key != self._query_key or self._cursor_url is None:
            self._query_key = key
            self._seen.clear()
            self._cursor_page = 1
            if tags:
                encoded = "+".join(quote_plus(part) for part in tags.split())
                self._cursor_url = (
                    f"{BASE}/search?q={encoded}&by-date=true&i=0"
                )
            else:
                self._cursor_url = f"{BASE}/"
        posts: list[GalleryPost] = []
        next_url = self._cursor_url
        while next_url and self._cursor_page <= page:
            try:
                html = self.http.get_text(
                    self.id,
                    next_url,
                    referer=self.referer,
                    timeout=(6.0, 22.0),
                )
            except NetworkError:
                if self._cursor_page == page:
                    raise
                break
            soup = BeautifulSoup(html or "", "lxml")
            cards = soup.select("article.post-outer-container")
            if self._cursor_page == page:
                for card in cards:
                    post = self._post(card)
                    if post is not None:
                        posts.append(post)
            else:
                # Keep the seen-ID set coherent while skipping earlier pages.
                for card in cards:
                    self._seen_id(card)
            pager = soup.select_one("a.blog-pager-older-link")
            next_url = (
                absolute_url(BASE, str(pager.get("href") or ""))
                if pager is not None
                else ""
            )
            self._cursor_page += 1
            self._cursor_url = next_url or None
        return GalleryPage(
            posts=tuple(posts),
            page=page,
            has_more=bool(next_url),
            total=0,
        )

    def _seen_id(self, card) -> str:
        link = card.select_one("a[href]")
        if link is None:
            return ""
        href = str(link.get("href") or "")
        post_id = href.rstrip("/").split("/")[-1]
        post_id = re.sub(r"\.html?$", "", post_id)
        if post_id:
            self._seen.add(post_id)
        return post_id

    def _post(self, card) -> GalleryPost | None:
        link = card.select_one("a[href]")
        image = card.select_one("img[src]")
        if link is None or image is None:
            return None
        href = str(link.get("href") or "")
        post_id = re.sub(r"\.html?$", "", href.rstrip("/").split("/")[-1])
        if not post_id or post_id in self._seen:
            return None
        preview = absolute_url(BASE, str(image.get("src") or ""))
        if not preview:
            return None
        clean = preview.split("?", 1)[0].split("#", 1)[0]
        original = _TAG_RE.sub("", clean)
        if not original:
            return None
        sample = f"{original}-pc-2k.jpg"
        tags: list[str] = []
        for tag in str(link.get("aria-label") or "").split(","):
            value = tag.strip()
            if not value or value.startswith("#") or value.lower() == "wallpaper":
                continue
            if value not in tags:
                tags.append(value)
        self._seen.add(post_id)
        return GalleryPost(
            site=self.id,
            id=post_id,
            preview_url=preview,
            sample_url=absolute_url(BASE, sample),
            file_url=absolute_url(BASE, original),
            width=0,
            height=0,
            file_ext="jpg",
            tags=tuple(tags),
            score=0,
            rating="s",
            page_url=absolute_url(BASE, href),
        )
