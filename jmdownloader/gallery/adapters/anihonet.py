"""anihonetwallpaper.com adapter.

The listing already exposes both the thumbnail and the original image link,
plus the original dimensions in the post excerpt (e.g. ``4096×3077``).
"""
from __future__ import annotations

import re

from bs4 import BeautifulSoup

from ..models import Capabilities, GalleryPage, GalleryPost, SearchQuery
from .base import SiteAdapter, absolute_url, ext_from_url, to_int

BASE = "https://anihonetwallpaper.com"
PAGE_SIZE = 21
_POST_ID_RE = re.compile(r"/post/(\d+)")
_TRAILING_ID_RE = re.compile(r"/(\d+)/?$")
_DIGITS_RE = re.compile(r"(\d+)")
_SIZE_RE = re.compile(r"(\d{3,5})\s*[×x]\s*(\d{3,5})")
_THUMB_SIZE_RE = re.compile(r"-(\d+)x(\d+)\.(?:jpe?g|png|webp)", re.IGNORECASE)


def _original_from_preview(url: str) -> str:
    value = (url or "").strip()
    if not value:
        return ""
    if "wp.com" in value:
        value = re.sub(r"i\d\.wp\.com/", "", value)
        value = re.sub(r"\?fit=\d+,\d+", "", value)
        return value
    return re.sub(r"-\d+x\d+\.(jpe?g|png|webp)", r".\1", value, flags=re.IGNORECASE)


class AnihonetWallpaperAdapter(SiteAdapter):
    id = "anihonetwallpaper"
    name = "Anihonet Wallpaper"
    base_url = BASE
    capabilities = Capabilities(
        rating_filters=("safe", "all"),
        detail=False,
        max_page=0,
        tag_suggest=False,
    )

    def __init__(self, http, settings=None, *, site: str = "anihonetwallpaper") -> None:
        super().__init__(http, settings, site_id=site)
        self.name = "Anihonet Wallpaper"
        self.base_url = BASE

    def search(self, query: SearchQuery) -> GalleryPage:
        page = max(1, int(query.page))
        tags = self.normalize_tags(query.tags)
        params = {"s": tags} if tags else None
        html = self.http.get_text(
            self.id,
            f"{BASE}/page/{page}",
            params=params,
            referer=self.referer,
            timeout=(5.0, 18.0),
        )
        soup = BeautifulSoup(html or "", "lxml")
        cards = soup.select("main .post_box")
        posts: list[GalleryPost] = []
        for card in cards:
            post = self._post(card)
            if post is not None:
                posts.append(post)
        return GalleryPage(
            posts=tuple(posts),
            page=page,
            has_more=len(cards) >= PAGE_SIZE,
            total=0,
        )

    def _post(self, card) -> GalleryPost | None:
        link = card.select_one(".posttitle a")
        image = card.select_one(".thumbnail-image")
        if link is None or image is None:
            return None
        href = str(link.get("href") or "")
        match = (
            _POST_ID_RE.search(href)
            or _TRAILING_ID_RE.search(href)
            or _DIGITS_RE.search(href)
        )
        if not match:
            return None
        post_id = match.group(1)
        preview = str(image.get("data-src") or "").strip()
        if not preview:
            return None
        original_link = card.select_one("a.luminous")
        file_url = (
            str(original_link.get("href") or "") if original_link is not None else ""
        )
        if not file_url:
            file_url = _original_from_preview(preview)
        width = 0
        height = 0
        excerpt = card.select_one(".post_excerpt")
        if excerpt is not None:
            size = _SIZE_RE.search(excerpt.get_text(" ", strip=True))
            if size:
                width = to_int(size.group(1))
                height = to_int(size.group(2))
        if width <= 0 or height <= 0:
            width = to_int(image.get("width"))
            height = to_int(image.get("height"))
        preview_width = 0
        preview_height = 0
        size = _THUMB_SIZE_RE.search(preview)
        if size:
            preview_width = to_int(size.group(1))
            preview_height = to_int(size.group(2))
        tags: list[str] = []
        for tag in card.select(".itiran a[rel*=tag]"):
            text = tag.get_text(" ", strip=True)
            if text and text not in tags:
                tags.append(text)
        return GalleryPost(
            site=self.id,
            id=post_id,
            preview_url=absolute_url(BASE, preview),
            sample_url="",
            file_url=absolute_url(BASE, file_url),
            width=width,
            height=height,
            file_ext=ext_from_url(file_url, "jpg"),
            tags=tuple(tags),
            score=0,
            rating="s",
            page_url=absolute_url(BASE, href),
            preview_width=preview_width,
            preview_height=preview_height,
        )
