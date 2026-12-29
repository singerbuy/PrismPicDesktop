"""16knote.com / 16k.club adapters.

Both sites expose a server-rendered HTML waterfall.  A post can contain a
video or a sequence of images; the gallery uses the first media item as the
cover/original and keeps the post's list dimensions when available.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable

from bs4 import BeautifulSoup

from ..errors import NetworkError
from ..models import Capabilities, GalleryImage, GalleryPage, GalleryPost, SearchQuery
from .base import SiteAdapter, absolute_url, ext_from_url, to_int

_ID_RE = re.compile(r"(\d+)/?$")


@dataclass(frozen=True)
class _Site:
    site_id: str
    name: str
    host: str
    page_size: int
    card_selector: str
    link_selector: str
    media_selector: str
    badge_selector: str
    rating: str
    thumb: Callable[[str], str]


def _note_thumb(url: str) -> str:
    value = (url or "").strip()
    if value.startswith("https://img.16knote.com/"):
        value = "https://i3.wp.com/" + value.split("https://", 1)[1]
    if value:
        value += "&w=400" if "?" in value else "?w=400"
    return value


def _club_thumb(url: str) -> str:
    return (url or "").strip()


_SITES: dict[str, _Site] = {
    "16knote": _Site(
        site_id="16knote",
        name="16K Note",
        host="16knote.com",
        page_size=90,
        card_selector=".waterfall-item",
        link_selector="a.waterfall-card",
        media_selector=".post-media-list > figure.post-media",
        badge_selector=".waterfall-tag",
        rating="s",
        thumb=_note_thumb,
    ),
    "16kclub": _Site(
        site_id="16kclub",
        name="16K Club",
        host="16k.club",
        page_size=30,
        card_selector=".grid-item",
        link_selector='a[href^="/post/"]',
        media_selector='div.text-center[style*="margin-bottom:0.5rem"]',
        badge_selector=".badge.text-bg-dark",
        rating="e",
        thumb=_club_thumb,
    ),
}


class SixteenKAdapter(SiteAdapter):
    capabilities = Capabilities(
        rating_filters=("safe", "all"),
        detail=True,
        max_page=0,
        tag_suggest=False,
    )

    def __init__(self, http, settings=None, *, site: str = "16knote") -> None:
        super().__init__(http, settings, site_id=site)
        self.config = _SITES.get(site, _SITES["16knote"])
        self.name = self.config.name
        self.base_url = f"https://{self.config.host}"

    def search(self, query: SearchQuery) -> GalleryPage:
        # The upstream rule ignores tags; the sites have no stable tag search.
        if (
            self.safe_mode
            and query.rating != "all"
            and self.config.rating == "e"
        ):
            return GalleryPage(
                posts=(), page=max(1, int(query.page)), has_more=False, total=0
            )
        page = max(1, int(query.page))
        html = self.http.get_text(
            self.id,
            f"{self.base_url}/",
            params={"p": page, "size": self.config.page_size},
            referer=self.referer,
            timeout=(6.0, 20.0),
        )
        soup = BeautifulSoup(html or "", "lxml")
        posts: list[GalleryPost] = []
        for card in soup.select(self.config.card_selector):
            post = self._list_post(card)
            if post is not None:
                posts.append(post)
        return GalleryPage(
            posts=tuple(posts),
            page=page,
            has_more=len(posts) >= self.config.page_size,
            total=0,
        )

    def detail(self, post: GalleryPost) -> GalleryPost:
        try:
            html = self.http.get_text(
                self.id,
                f"{self.base_url}/post/{post.id}/",
                referer=self.referer,
                timeout=(6.0, 20.0),
            )
        except NetworkError:
            return post
        soup = BeautifulSoup(html or "", "lxml")
        media = soup.select(self.config.media_selector)
        if not media:
            return post
        images: list[GalleryImage] = []
        for item in media:
            video = item.find("video")
            if video is not None:
                source = item.find("source", attrs={"src": True})
                file_url = str(
                    (source.get("src") if source is not None else "")
                    or video.get("src")
                    or ""
                )
                if not file_url:
                    continue
                file_url = absolute_url(self.base_url, file_url)
                poster = absolute_url(
                    self.base_url,
                    str(video.get("poster") or post.preview_url),
                )
                images.append(
                    GalleryImage(
                        preview_url=poster,
                        sample_url=poster,
                        file_url=file_url,
                        width=to_int(video.get("width"), post.width) or post.width,
                        height=to_int(video.get("height"), post.height) or post.height,
                        file_ext="mp4",
                        media_type="video",
                    )
                )
            else:
                image = item.find("img")
                if image is None:
                    continue
                file_url = str(
                    image.get("data-src") or image.get("src") or ""
                )
                if not file_url:
                    continue
                file_url = absolute_url(self.base_url, file_url)
                preview = self.config.thumb(file_url)
                ext = ext_from_url(file_url, post.file_ext or "jpg")
                images.append(
                    GalleryImage(
                        preview_url=preview,
                        sample_url=file_url,
                        file_url=file_url,
                        width=to_int(image.get("width"), post.width) or post.width,
                        height=to_int(image.get("height"), post.height) or post.height,
                        file_ext=ext,
                        media_type="image",
                    )
                )
        if not images:
            return post
        first = images[0]
        updated = post.with_details(
            file_url=first.file_url,
            width=first.width,
            height=first.height,
            file_ext=first.file_ext,
        )
        return updated.with_images(tuple(images))

    def _list_post(self, card) -> GalleryPost | None:
        link = card.select_one(self.config.link_selector)
        image = card.find("img")
        if link is None or image is None:
            return None
        href = str(link.get("href") or "")
        match = _ID_RE.search(href)
        if not match:
            return None
        post_id = match.group(1)
        direct = str(image.get("data-src") or image.get("src") or "")
        if not direct:
            return None
        preview = self.config.thumb(direct)
        width = to_int(image.get("width"))
        height = to_int(image.get("height"))
        badge = ""
        badge_node = card.select_one(self.config.badge_selector)
        if badge_node is not None:
            badge = badge_node.get_text(" ", strip=True).lower()
        is_video = badge == "mp4"
        return GalleryPost(
            site=self.id,
            id=post_id,
            preview_url=absolute_url(self.base_url, preview),
            sample_url="",
            file_url="",
            width=width,
            height=height,
            file_ext="mp4" if is_video else "jpg",
            tags=(),
            score=0,
            rating=self.config.rating,
            page_url=f"{self.base_url}/post/{post_id}/",
        )
