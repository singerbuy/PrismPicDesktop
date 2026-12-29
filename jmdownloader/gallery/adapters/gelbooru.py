"""gelbooru.com adapter (HTML listing, mirroring the reference userscript)."""
from __future__ import annotations

import html as _html
import re

from ..errors import AdapterUnavailable, NetworkError
from ..models import (
    Capabilities,
    GalleryPage,
    GalleryPost,
    PopularOption,
    SearchQuery,
)
from .base import (
    SiteAdapter,
    absolute_url,
    ext_from_url,
    has_rating_tag,
    to_int,
)

BASE = "https://gelbooru.com"
PAGE_SIZE = 42
_ID_RE = re.compile(r"[?&]id=(\d+)", re.IGNORECASE)
_SIZE_RE = re.compile(r"Size:\s*(\d+)\s*[x×]\s*(\d+)", re.IGNORECASE)
_THUMB_TO_SAMPLE = re.compile(
    r"/thumbnails/([^/]+/[^/]+)/thumbnail_([^/?]+)\.jpg", re.IGNORECASE
)
_THUMB_TO_FILE = re.compile(
    r"/thumbnails/([^/]+/[^/]+)/thumbnail_([^/?]+)\.jpg", re.IGNORECASE
)


def _soup(html: str):
    try:
        from bs4 import BeautifulSoup
    except Exception as exc:  # pragma: no cover - dependency guard
        raise AdapterUnavailable(
            "缺少 beautifulsoup4 / lxml 依赖，请重新安装程序"
        ) from exc
    return BeautifulSoup(html, "lxml")


class GelbooruAdapter(SiteAdapter):
    capabilities = Capabilities(
        popular_options=(
            PopularOption("score", "分数榜"),
            PopularOption("favorites", "收藏榜"),
        ),
        rating_filters=("safe", "all"),
        detail=True,
    )

    def __init__(self, http, settings=None, *, site: str = "gelbooru") -> None:
        super().__init__(http, settings, site_id=site)
        self.name = "Gelbooru"
        self.base_url = BASE

    # -- search ----------------------------------------------------------
    def search(self, query: SearchQuery) -> GalleryPage:
        page = max(1, int(query.page))
        tags = self._build_tags(query, extra="")
        html = self._list_html(tags, page)
        soup = _soup(html)
        cards = soup.select(".thumbnail-container .thumbnail-preview")
        posts: list[GalleryPost] = []
        for card in cards:
            post = self._parse_card(card)
            if post is not None:
                posts.append(post)
        return GalleryPage(
            posts=tuple(posts),
            page=page,
            has_more=len(cards) >= PAGE_SIZE,
            total=0,
        )

    # -- popular ---------------------------------------------------------
    def popular(self, query: SearchQuery) -> GalleryPage:
        page = max(1, int(query.page))
        kind = (query.sort or "score").lower()
        # Gelbooru exposes ranking through the sort:<field>:desc meta tag.
        sort_tag = "sort:favorites:desc" if kind == "favorites" else "sort:score:desc"
        tags = self._build_tags(query, extra=sort_tag)
        html = self._list_html(tags, page)
        soup = _soup(html)
        cards = soup.select(".thumbnail-container .thumbnail-preview")
        posts: list[GalleryPost] = []
        for card in cards:
            post = self._parse_card(card)
            if post is not None:
                posts.append(post)
        return GalleryPage(
            posts=tuple(posts),
            page=page,
            has_more=len(cards) >= PAGE_SIZE,
            total=0,
        )

    # -- detail ----------------------------------------------------------
    def detail(self, post: GalleryPost) -> GalleryPost:
        try:
            html = self.http.get_text(
                self.id,
                f"{BASE}/index.php",
                params={"page": "post", "s": "view", "id": post.id},
                referer=self.referer,
                timeout=(4.0, 12.0),
            )
        except NetworkError:
            return post
        soup = _soup(html)
        image = (
            soup.select_one("#image")
            or soup.select_one("img#image")
            or soup.select_one(".flexi img")
        )
        file_url = ""
        width = post.width
        height = post.height
        if image is not None:
            file_url = str(image.get("src") or image.get("data-src") or "")
            width = to_int(image.get("width"), width) or width
            height = to_int(image.get("height"), height) or height
        if not width or not height:
            match = _SIZE_RE.search(soup.get_text(" ", strip=True))
            if match:
                width = width or to_int(match.group(1))
                height = height or to_int(match.group(2))

        tags: list[str] = []
        tag_types: dict[str, str] = {}
        for item in soup.select("#tag-sidebar li"):
            link = item.select_one("a")
            if link is None:
                continue
            tag = _html.unescape(link.get_text(strip=True))
            if not tag:
                continue
            classes = " ".join(item.get("class") or [])
            match = re.search(r"tag-type-([a-zA-Z]+)", classes)
            kind = match.group(1).lower() if match else "general"
            if kind not in ("artist", "copyright", "character", "general", "meta"):
                kind = "general"
            tags.append(tag)
            tag_types[tag] = kind
        if not tags:
            tags = list(post.tags)

        return post.with_details(
            tags=tuple(tags),
            tag_types=tag_types,
            file_url=absolute_url(BASE, file_url) if file_url else post.file_url,
            width=width,
            height=height,
            file_ext=ext_from_url(file_url, post.file_ext) if file_url else post.file_ext,
        )

    # -- helpers ---------------------------------------------------------
    def _list_html(self, tags: str, page: int) -> str:
        return self.http.get_text(
            self.id,
            f"{BASE}/index.php",
            params={
                "page": "post",
                "s": "list",
                "tags": tags,
                "pid": (max(1, page) - 1) * PAGE_SIZE,
            },
            referer=self.referer,
            timeout=(4.0, 12.0),
        )

    def _build_tags(self, query: SearchQuery, *, extra: str) -> str:
        tags = self.normalize_tags(query.tags)
        if not has_rating_tag(tags) and self.effective_rating(query):
            tags = f"{tags} rating:general".strip()
        if extra:
            tags = f"{tags} {extra}".strip()
        return tags

    @staticmethod
    def _parse_card(card) -> GalleryPost | None:
        link = card.select_one("a")
        href = str((link.get("href") if link is not None else "") or "")
        match = _ID_RE.search(href)
        if not match:
            return None
        post_id = match.group(1)
        image = card.select_one("img")
        if image is None:
            return None
        thumb = str(image.get("src") or "")
        if not thumb:
            return None
        tags = [
            _html.unescape(part)
            for part in str(image.get("title") or "").split()
            if part
        ]
        rating = ""
        for tag in tags:
            if tag.lower().startswith("rating:"):
                rating = tag.split(":", 1)[1][:1].lower()
                break
        lowered = {tag.lower() for tag in tags}
        if "animated_gif" in lowered or "gif" in lowered:
            file_ext = "gif"
        elif "video" in lowered or "mp4" in lowered or "webm" in lowered:
            file_ext = "webm"
        else:
            file_ext = "jpg"
        sample_url = _THUMB_TO_SAMPLE.sub(r"/samples/\1/sample_\2.jpg", thumb)
        file_url = _THUMB_TO_FILE.sub(rf"/images/\1/\2.{file_ext}", thumb)
        return GalleryPost(
            site="gelbooru",
            id=post_id,
            preview_url=absolute_url(BASE, thumb),
            sample_url=absolute_url(BASE, sample_url),
            file_url=absolute_url(BASE, file_url),
            width=0,
            height=0,
            file_ext=file_ext,
            tags=tuple(tags),
            score=0,
            rating=rating,
            page_url=absolute_url(BASE, href),
            source="",
        )
