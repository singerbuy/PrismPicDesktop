"""anime-pictures.net adapter.

The JSON API is public, but the original image host requires the long-lived
``kira=2`` cookie (the same cookie used by the site's own frontend).  Preview
and sample images are AVIF; Qt lacks AVIF in some builds, so the thumbnail
loader and viewer fall back to Pillow for those files.
"""
from __future__ import annotations

from dataclasses import replace

from ..errors import CapabilityUnavailable, NetworkError
from ..models import Capabilities, GalleryPage, GalleryPost, SearchQuery
from .base import SiteAdapter, to_int

API = "https://api.anime-pictures.net/api/v3"
PREVIEW = "https://opreviews.anime-pictures.net"
ORIGINAL = "https://oimages.anime-pictures.net"

_TAG_TYPES = {
    1: "character",
    2: "reference",
    3: "copyright",
    4: "artist",
    5: "general",
    6: "copyright",
    7: "meta",
}


def _ext(value: object, default: str = "jpg") -> str:
    ext = str(value or "").lstrip(".").lower()
    if ext == "jpeg":
        ext = "jpg"
    return ext if ext in ("jpg", "png", "gif", "webp", "bmp", "avif") else default


class AnimePicturesAdapter(SiteAdapter):
    id = "animepictures"
    name = "Anime Pictures"
    base_url = "https://anime-pictures.net"
    capabilities = Capabilities(
        rating_filters=("safe", "all"),
        detail=True,
        max_page=0,
        tag_suggest=False,
    )

    def __init__(self, http, settings=None, *, site: str = "animepictures") -> None:
        super().__init__(http, settings, site_id=site)
        self.name = "Anime Pictures"
        self.base_url = "https://anime-pictures.net"
        # oimages.anime-pictures.net returns HTML without this cookie.
        self.http.ensure_cookie(
            self.id,
            "kira",
            "2",
            domain=".anime-pictures.net",
            secure=True,
        )

    def search(self, query: SearchQuery) -> GalleryPage:
        page = max(1, int(query.page))
        params: dict[str, object] = {
            "page": page - 1,
            "lang": "zh_CN",
            "ldate": "0",
        }
        real_tags: list[str] = []
        orders: list[str] = []
        for token in self.normalize_tags(query.tags).split():
            if token.startswith("order_by:"):
                value = token.split(":", 1)[1].strip()
                if value:
                    orders.append(value)
            else:
                real_tags.append(token)
        if real_tags:
            params["search_tag"] = " ".join(real_tags)
        if orders:
            params["order_by"] = orders[0]
        try:
            data = self.http.get_json(
                self.id,
                f"{API}/posts",
                params=params,
                referer=self.referer,
                timeout=(6.0, 20.0),
            )
        except NetworkError as exc:
            raise CapabilityUnavailable(
                f"Anime Pictures 接口暂时不可用：{exc}"
            ) from exc
        if not isinstance(data, dict) or not isinstance(data.get("posts"), list):
            raise CapabilityUnavailable("Anime Pictures 接口返回了异常数据")
        posts: list[GalleryPost] = []
        for item in data["posts"]:
            if not isinstance(item, dict):
                continue
            post = self._post(item)
            if post is None:
                continue
            if self.safe_mode and query.rating != "all" and post.rating != "s":
                continue
            posts.append(post)
        max_pages = to_int(data.get("max_pages"))
        return GalleryPage(
            posts=tuple(posts),
            page=page,
            has_more=bool(max_pages and page < max_pages),
            total=to_int(data.get("posts_count")),
        )

    def detail(self, post: GalleryPost) -> GalleryPost:
        try:
            data = self.http.get_json(
                self.id,
                f"{API}/posts/{post.id}",
                referer=self.referer,
                timeout=(5.0, 18.0),
            )
        except Exception:
            return post
        if not isinstance(data, dict):
            return post
        api_post = data.get("post") if isinstance(data.get("post"), dict) else {}
        md5 = str(api_post.get("md5") or "")
        raw_ext = str(api_post.get("ext") or post.file_ext)
        ext = _ext(raw_ext, post.file_ext or "jpg")
        file_url = post.file_url
        if md5:
            file_url = f"{ORIGINAL}/{md5[:3]}/{md5}{raw_ext}"
        tags: list[str] = []
        tag_types: dict[str, str] = {}
        for item in data.get("tags") or []:
            if not isinstance(item, dict):
                continue
            tag = item.get("tag")
            if not isinstance(tag, dict):
                continue
            name = str(tag.get("tag") or "").strip()
            if not name:
                continue
            jp = str(tag.get("tag_jp") or "").strip()
            label = f"{name}[{jp}]" if jp else name
            tags.append(label)
            tag_types[label] = _TAG_TYPES.get(
                to_int(tag.get("type")), "general"
            )
        width = to_int(api_post.get("width"), post.width) or post.width
        height = to_int(api_post.get("height"), post.height) or post.height
        file_size = to_int(api_post.get("size"), post.file_size) or post.file_size
        updated = post.with_details(
            tags=tuple(tags) or post.tags,
            tag_types=tag_types,
            file_url=file_url,
            width=width,
            height=height,
            file_ext=ext,
        )
        return replace(updated, file_size=file_size)

    def _post(self, item: dict) -> GalleryPost | None:
        post_id = str(item.get("id") or "")
        md5 = str(item.get("md5") or "")
        if not post_id or not md5:
            return None
        raw_ext = str(item.get("ext") or ".jpg")
        ext = _ext(raw_ext, "jpg")
        width = to_int(item.get("width"))
        height = to_int(item.get("height"))
        rating = "s" if to_int(item.get("erotics")) == 0 else "q"
        return GalleryPost(
            site=self.id,
            id=post_id,
            preview_url=f"{PREVIEW}/{md5[:3]}/{md5}_cp.avif",
            sample_url=f"{PREVIEW}/{md5[:3]}/{md5}_bp.avif",
            file_url=f"{ORIGINAL}/{md5[:3]}/{md5}{raw_ext}",
            width=width,
            height=height,
            file_ext=ext,
            tags=(),
            score=to_int(item.get("score_number")),
            rating=rating,
            page_url=f"{self.base_url}/posts/{post_id}",
            file_size=to_int(item.get("size")),
        )
