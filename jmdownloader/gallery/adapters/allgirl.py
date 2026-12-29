"""allgirl.booru.org adapter.

The site exposes an HTML listing (20 posts per page) and a detail page whose
``#image`` element points at the original file.  There is no JSON API and no
separate sample URL; the list thumbnail is the preview, and the detail image is
the original.
"""
from __future__ import annotations

import re

from bs4 import BeautifulSoup

from ..errors import NetworkError
from ..models import Capabilities, GalleryPage, GalleryPost, SearchQuery
from .base import (
    SiteAdapter,
    absolute_url,
    ext_from_url,
    to_int,
)

BASE = "https://allgirl.booru.org"
PER_PAGE = 20
_SIZE_RE = re.compile(r"Size:\s*(\d+)\s*x\s*(\d+)", re.IGNORECASE)
# List thumbnails are only ~80-110 px wide on thumbs.booru.org, while the
# original image lives on img.booru.org under the same directory + hash.
# Deriving the original URL directly avoids a detail-page request per card and
# lets the waterfall upgrade to a sharp image on large / high-DPI layouts.
_THUMB_URL_RE = re.compile(
    r"^https?://thumbs\.booru\.org/(?P<board>[^/]+)/thumbnails/+"
    r"(?P<dir>[^/]+)/thumbnail_(?P<hash>[0-9a-f]+)\.(?P<ext>[a-zA-Z0-9]+)$",
    re.IGNORECASE,
)


def _original_from_preview(url: str) -> str:
    match = _THUMB_URL_RE.match((url or "").strip())
    if match is None:
        return ""
    return (
        f"https://img.booru.org/{match['board']}//images/"
        f"{match['dir']}/{match['hash']}.{match['ext']}"
    )


class AllGirlAdapter(SiteAdapter):
    id = "allgirl"
    name = "All Girl"
    base_url = BASE
    capabilities = Capabilities(
        rating_filters=("safe", "all"),
        detail=True,
        max_page=0,
        tag_suggest=False,
    )

    def __init__(self, http, settings=None, *, site: str = "allgirl") -> None:
        super().__init__(http, settings, site_id=site)
        self.name = "All Girl"
        self.base_url = BASE

    def search(self, query: SearchQuery) -> GalleryPage:
        page = max(1, int(query.page))
        # This site's WAF challenges requests containing a rating: tag (and
        # sometimes any tags query) for non-browser clients, so the rating
        # filter is applied locally instead of appended to the URL.
        tags = self.normalize_tags(query.tags)
        params = {
            "page": "post",
            "s": "list",
            "pid": (page - 1) * PER_PAGE,
        }
        if tags:
            params["tags"] = tags
        html = self.http.get_text(
            self.id,
            f"{BASE}/index.php",
            params=params,
            referer=self.referer,
            timeout=(5.0, 18.0),
        )
        soup = BeautifulSoup(html or "", "lxml")
        posts: list[GalleryPost] = []
        for element in soup.select(".content .thumb"):
            post = self._post(element)
            if post is not None:
                posts.append(post)
        has_more = len(posts) >= PER_PAGE
        if self.safe_mode and query.rating != "all":
            posts = [post for post in posts if post.rating in ("", "s")]
        return GalleryPage(
            posts=tuple(posts),
            page=page,
            has_more=has_more,
            total=0,
        )

    def detail(self, post: GalleryPost) -> GalleryPost:
        try:
            html = self.http.get_text(
                self.id,
                f"{BASE}/index.php",
                params={"page": "post", "s": "view", "id": post.id},
                referer=self.referer,
                timeout=(5.0, 18.0),
            )
        except NetworkError:
            return post
        soup = BeautifulSoup(html or "", "lxml")
        image = soup.select_one("#image")
        file_url = str(image.get("src") or "") if image is not None else ""
        if not file_url:
            return post
        text = soup.get_text(" ", strip=True)
        width = post.width
        height = post.height
        match = _SIZE_RE.search(text)
        if match:
            width = to_int(match.group(1))
            height = to_int(match.group(2))
        return post.with_details(
            file_url=absolute_url(BASE, file_url),
            width=width,
            height=height,
            file_ext=ext_from_url(file_url, post.file_ext or "jpg"),
        )

    def _post(self, element) -> GalleryPost | None:
        anchor = element.find("a")
        image = element.find("img")
        if anchor is None or image is None:
            return None
        raw_id = str(anchor.get("id") or "").strip()
        post_id = raw_id[1:] if raw_id.startswith("p") else raw_id
        if not post_id:
            return None
        preview = str(image.get("src") or "").strip()
        if not preview:
            return None
        preview = absolute_url(BASE, preview)
        file_url = _original_from_preview(preview)
        title = str(image.get("title") or "").strip()
        tokens = [token for token in title.split() if token]
        rating = ""
        score = 0
        tags: list[str] = []
        for token in tokens:
            lowered = token.lower()
            if lowered.startswith("rating:"):
                value = lowered.split(":", 1)[1]
                rating = {"safe": "s", "questionable": "q", "explicit": "e"}.get(
                    value, ""
                )
            elif lowered.startswith("score:"):
                score = to_int(token.split(":", 1)[1])
            else:
                tags.append(token)
        href = str(anchor.get("href") or "")
        return GalleryPost(
            site=self.id,
            id=post_id,
            preview_url=preview,
            sample_url="",
            file_url=file_url,
            width=0,
            height=0,
            file_ext="jpg",
            tags=tuple(tags),
            score=score,
            rating=rating or ("s" if self.safe_mode else ""),
            page_url=absolute_url(BASE, href) or f"{BASE}/index.php?page=post&s=view&id={post_id}",
        )
