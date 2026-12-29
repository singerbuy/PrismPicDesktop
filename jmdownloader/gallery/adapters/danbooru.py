"""danbooru.donmai.us adapter."""
from __future__ import annotations

import datetime as _dt

from ..errors import CapabilityUnavailable, NetworkError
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

BASE = "https://danbooru.donmai.us"
PERIODS = ("day", "week", "month")
ANON_MAX_PAGE = 25  # 1000 results / 40 per page for anonymous visitors


class DanbooruAdapter(SiteAdapter):
    capabilities = Capabilities(
        popular_options=(
            PopularOption("popular", "人气榜", PERIODS),
            PopularOption("score", "评分榜"),
        ),
        sort_options=(("最新", ""), ("分数", "order:score"), ("随机", "order:random")),
        rating_filters=("safe", "all"),
        max_page=ANON_MAX_PAGE,
        tag_suggest=True,
        detail=True,
    )

    def __init__(self, http, settings=None, *, site: str = "danbooru") -> None:
        super().__init__(http, settings, site_id=site)
        self.name = "Danbooru"
        self.base_url = BASE

    # -- search ----------------------------------------------------------
    def search(self, query: SearchQuery) -> GalleryPage:
        page = max(1, min(ANON_MAX_PAGE, int(query.page)))
        tags = self._build_tags(query)
        data = self.http.get_json(
            self.id,
            f"{BASE}/posts.json",
            params={"tags": tags, "page": page, "limit": 40},
            referer=self.referer,
            timeout=(4.0, 12.0),
        )
        if not isinstance(data, list):
            raise NetworkError("Danbooru 返回了非列表数据")
        posts = tuple(
            self._post(item)
            for item in data
            if isinstance(item, dict) and not item.get("is_banned")
        )
        return GalleryPage(
            posts=posts,
            page=page,
            has_more=len(posts) >= 40 and page < ANON_MAX_PAGE,
            total=0,
        )

    # -- popular ---------------------------------------------------------
    def popular(self, query: SearchQuery) -> GalleryPage:
        kind = (query.sort or "popular").lower()
        if kind == "score":
            tags = self._build_tags(query)
            if "order:" not in tags:
                tags = f"{tags} order:score".strip()
            page = max(1, min(ANON_MAX_PAGE, int(query.page)))
            data = self.http.get_json(
                self.id,
                f"{BASE}/posts.json",
                params={"tags": tags, "page": page, "limit": 40},
                referer=self.referer,
                timeout=(4.0, 12.0),
            )
            if not isinstance(data, list):
                raise CapabilityUnavailable("Danbooru 的评分榜返回了异常数据")
            posts = tuple(
                self._post(item)
                for item in data
                if isinstance(item, dict) and not item.get("is_banned")
            )
            return GalleryPage(
                posts=posts,
                page=page,
                has_more=len(posts) >= 40 and page < ANON_MAX_PAGE,
                total=0,
            )
        period = query.period if query.period in PERIODS else "week"
        today = _dt.date.today().isoformat()
        try:
            data = self.http.get_json(
                self.id,
                f"{BASE}/explore/posts/popular.json",
                params={"date": today, "scale": period},
                referer=f"{BASE}/explore/posts/popular",
                timeout=(4.0, 12.0),
            )
        except NetworkError as exc:
            raise CapabilityUnavailable(
                f"Danbooru 的榜单接口不可用：{exc}"
            ) from exc
        if isinstance(data, dict):
            data = data.get("posts") or data.get("data") or []
        if not isinstance(data, list):
            raise CapabilityUnavailable("Danbooru 的榜单接口返回异常")
        posts = tuple(
            self._post(item)
            for item in data
            if isinstance(item, dict) and not item.get("is_banned")
        )
        return GalleryPage(posts=posts, page=1, has_more=False, total=len(posts))

    # -- detail ----------------------------------------------------------
    def detail(self, post: GalleryPost) -> GalleryPost:
        try:
            data = self.http.get_json(
                self.id,
                f"{BASE}/posts/{post.id}.json",
                referer=f"{BASE}/posts/{post.id}",
                timeout=(4.0, 12.0),
            )
        except NetworkError:
            return post
        if not isinstance(data, dict):
            return post
        file_url = str(
            data.get("file_url")
            or data.get("large_file_url")
            or data.get("preview_file_url")
            or post.file_url
        )
        return post.with_details(
            tags=tuple(self._tags(data)) or post.tags,
            tag_types=self._tag_types(data),
            file_url=absolute_url(BASE, file_url),
            width=to_int(data.get("image_width"), post.width) or post.width,
            height=to_int(data.get("image_height"), post.height) or post.height,
            file_ext=str(data.get("file_ext") or post.file_ext),
        )

    # -- tag completion --------------------------------------------------
    def suggest_tags(self, prefix: str, limit: int = 10) -> list[str]:
        prefix = (prefix or "").strip()
        if not prefix:
            return []
        try:
            data = self.http.get_json(
                self.id,
                f"{BASE}/autocomplete.json",
                params={"search[query]": prefix, "type": "tag"},
                referer=self.referer,
                timeout=(3.0, 10.0),
                retries=1,
            )
        except Exception:
            return []
        result: list[str] = []
        if isinstance(data, list):
            for item in data:
                if isinstance(item, str):
                    name = item
                elif isinstance(item, dict):
                    name = str(item.get("value") or item.get("label") or item.get("name") or "")
                else:
                    continue
                name = name.strip()
                if name and name not in result:
                    result.append(name)
                if len(result) >= limit:
                    break
        return result

    # -- helpers ---------------------------------------------------------
    def _build_tags(self, query: SearchQuery) -> str:
        tags = self.normalize_tags(query.tags)
        if not has_rating_tag(tags) and self.effective_rating(query):
            tags = f"{tags} rating:g".strip()
        return tags

    def _tags(self, data: dict) -> list[str]:
        raw = data.get("tag_string")
        if raw:
            return [part for part in str(raw).split() if part]
        return []

    @staticmethod
    def _tag_types(data: dict) -> dict[str, str]:
        mapping: dict[str, str] = {}
        for key, kind in (
            ("tag_string_artist", "artist"),
            ("tag_string_copyright", "copyright"),
            ("tag_string_character", "character"),
        ):
            for tag in str(data.get(key) or "").split():
                mapping[tag] = kind
        return mapping

    @staticmethod
    def _rating(value: object) -> str:
        return {"g": "s", "s": "q", "q": "q", "e": "e"}.get(
            str(value or "").lower(), ""
        )

    def _post(self, item: dict) -> GalleryPost:
        post_id = str(item.get("id") or "")
        file_url = str(
            item.get("file_url")
            or item.get("large_file_url")
            or item.get("preview_file_url")
            or ""
        )
        preview = str(item.get("preview_file_url") or item.get("large_file_url") or file_url)
        sample = str(item.get("large_file_url") or item.get("preview_file_url") or file_url)
        tags = tuple(self._tags(item))
        return GalleryPost(
            site=self.id,
            id=post_id,
            preview_url=absolute_url(BASE, preview),
            sample_url=absolute_url(BASE, sample),
            file_url=absolute_url(BASE, file_url),
            width=to_int(item.get("image_width") or item.get("large_image_width")),
            height=to_int(item.get("image_height") or item.get("large_image_height")),
            file_ext=str(item.get("file_ext") or ext_from_url(file_url)),
            tags=tags,
            tag_types=self._tag_types(item),
            score=to_int(item.get("score")),
            rating=self._rating(item.get("rating")),
            page_url=f"{BASE}/posts/{post_id}",
            source=str(item.get("source") or ""),
            preview_width=to_int(item.get("preview_file_width")),
            preview_height=to_int(item.get("preview_file_height")),
            sample_width=to_int(item.get("sample_file_width")),
            sample_height=to_int(item.get("sample_file_height")),
            file_size=to_int(item.get("file_size")),
            sample_size=to_int(item.get("sample_file_size")),
            preview_size=to_int(item.get("preview_file_size")),
        )
