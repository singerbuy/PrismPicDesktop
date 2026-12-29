"""misskon.com adapter — cosplay category only.

Ported from the MissKon browser rule.  Only posts carrying the ``Cosplay`` tag
(``/tag/cosplay/``) are shown, both when browsing and when searching.  List
pages are WordPress HTML cards; full albums come from the WP REST endpoint
``/wp-json/wp/v2/posts/{id}`` whose ``content.rendered`` contains every image.
"""
from __future__ import annotations

import json
import re
from dataclasses import replace

from bs4 import BeautifulSoup

from ..errors import CapabilityUnavailable, NetworkError
from ..models import Capabilities, GalleryImage, GalleryPage, GalleryPost, SearchQuery
from .base import SiteAdapter, absolute_url, ext_from_url

BASE = "https://misskon.com"
COSPLAY_URL = f"{BASE}/tag/cosplay/"
THUMB_WIDTH = 600
THUMB_HEIGHT = 315
PAGE_SIZE = 20
_ID_RE = re.compile(r"/(\d+)-")
_IMAGE_HOST_RE = re.compile(r"^https?://(?:[a-z0-9-]+\.)?misskon\.com/", re.IGNORECASE)
_DIM_RE = re.compile(
    r"Dimensions:</strong>\s*(\d+)\s*(?:&#215;|×|x)\s*(\d+)", re.IGNORECASE
)
_DATA_URI = re.compile(r"^data:", re.IGNORECASE)


def _is_cosplay(article) -> bool:
    for link in article.select(".post-cats a"):
        text = link.get_text(" ", strip=True).strip().lower()
        href = str(link.get("href") or "").lower()
        if text == "cosplay" or "/tag/cosplay/" in href or "/category/cosplay/" in href:
            return True
    return False


def _preview_of(image) -> str:
    if image is None:
        return ""
    for attr in ("data-src", "data-srcset", "src", "srcset"):
        raw = str(image.get(attr) or "").strip()
        if not raw or _DATA_URI.match(raw):
            continue
        if attr.endswith("srcset"):
            raw = raw.split(",")[0].strip().split()[0]
        if raw.startswith("http://") or raw.startswith("https://"):
            return raw
    return ""


class MisskonAdapter(SiteAdapter):
    id = "misskon"
    name = "MissKon"
    base_url = BASE
    capabilities = Capabilities(
        rating_filters=("safe", "all"),
        detail=True,
        max_page=0,
        tag_suggest=False,
    )

    def __init__(self, http, settings=None) -> None:
        super().__init__(http, settings)
        self.name = "MissKon"
        self.base_url = BASE

    # -- list ------------------------------------------------------------
    def search(self, query: SearchQuery) -> GalleryPage:
        page = max(1, int(query.page))
        pathname = "/tag/cosplay/"
        if page > 1:
            pathname += f"page/{page}/"
        word = self.normalize_tags(query.tags)
        params = {"s": word} if word else None
        url = f"{BASE}{pathname}"
        try:
            html = self.http.get_text(
                self.id,
                url,
                params=params,
                referer=self.referer,
                timeout=(8.0, 28.0),
            )
        except NetworkError as exc:
            raise CapabilityUnavailable(f"MissKon 列表加载失败：{exc}") from exc
        soup = BeautifulSoup(html, "lxml")
        cards = soup.select("article.item-list")
        posts: list[GalleryPost] = []
        for article in cards:
            if not _is_cosplay(article):
                continue
            link = article.select_one(".post-thumbnail a[href]") or article.select_one(
                "h2.post-box-title a[href]"
            )
            href = str(link.get("href") or "").strip() if link else ""
            match = _ID_RE.search(href)
            if match is None:
                continue
            preview = _preview_of(article.select_one(".post-thumbnail img"))
            if not preview:
                continue
            title_node = article.select_one("h2.post-box-title a")
            title = title_node.get_text(" ", strip=True) if title_node else ""
            tags = list(
                dict.fromkeys(
                    node.get_text(" ", strip=True)
                    for node in article.select(".post-cats a")
                    if node.get_text(" ", strip=True)
                )
            )
            posts.append(
                GalleryPost(
                    site=self.id,
                    id=match.group(1),
                    title=title,
                    preview_url=absolute_url(BASE, preview),
                    sample_url=absolute_url(BASE, preview),
                    file_url="",
                    width=THUMB_WIDTH,
                    height=THUMB_HEIGHT,
                    file_ext="webp",
                    tags=tuple(tags),
                    rating="e",
                    page_url=absolute_url(BASE, href),
                    images=(),
                )
            )
        return GalleryPage(
            posts=tuple(posts),
            page=page,
            has_more=len(cards) >= PAGE_SIZE,
            total=0,
        )

    # -- detail ----------------------------------------------------------
    def detail(self, post: GalleryPost) -> GalleryPost:
        post_id = str(post.id or "").strip()
        if not post_id.isdigit():
            return post
        url = f"{BASE}/wp-json/wp/v2/posts/{post_id}?_fields=id,title,content,link,date"
        try:
            raw = self.http.get_text(
                self.id,
                url,
                referer=self.referer,
                timeout=(8.0, 28.0),
            )
            data = json.loads(raw)
        except (NetworkError, ValueError) as exc:
            raise CapabilityUnavailable(f"MissKon 详情加载失败：{exc}") from exc
        if not isinstance(data, dict):
            return post
        content = data.get("content")
        html = str(content.get("rendered") or "") if isinstance(content, dict) else ""
        if not html:
            return post
        dim_match = _DIM_RE.search(html)
        width = int(dim_match.group(1)) if dim_match else 2000
        height = int(dim_match.group(2)) if dim_match else 3000
        soup = BeautifulSoup(html, "lxml")
        images: list[GalleryImage] = []
        seen: set[str] = set()
        for image in soup.find_all("img"):
            src = str(image.get("src") or image.get("data-src") or "").strip()
            if not src or not _IMAGE_HOST_RE.match(src) or src in seen:
                continue
            seen.add(src)
            images.append(
                GalleryImage(
                    preview_url=src,
                    sample_url=src,
                    file_url=src,
                    width=width,
                    height=height,
                    file_ext=ext_from_url(src, "webp"),
                    media_type="image",
                )
            )
        if not images:
            return post
        title_html = data.get("title")
        if isinstance(title_html, dict):
            title_html = str(title_html.get("rendered") or "")
        title = BeautifulSoup(str(title_html or ""), "lxml").get_text(" ", strip=True)
        first = images[0]
        return replace(
            post,
            title=title or post.title,
            sample_url=first.file_url,
            file_url=first.file_url,
            tags=post.tags or ("Cosplay",),
            images=tuple(images),
        )
