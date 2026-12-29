"""moebooru adapter: yande.re and konachan.com."""
from __future__ import annotations

from ..errors import CapabilityUnavailable, InvalidQuery, NetworkError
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
    split_tags,
    to_int,
)

SITES = {
    "yande": ("yande.re", "https://yande.re"),
    "konachan": ("Konachan", "https://konachan.com"),
}

PERIODS = ("day", "week", "month")


class MoebooruAdapter(SiteAdapter):
    capabilities = Capabilities(
        popular_options=(
            PopularOption("popular", "人气榜", PERIODS),
            PopularOption("score", "分数榜"),
        ),
        sort_options=(("最新", ""), ("分数", "order:score"), ("随机", "order:random")),
        rating_filters=("safe", "all"),
        tag_suggest=True,
        detail=True,
    )

    def __init__(self, http, settings=None, *, site: str = "yande") -> None:
        super().__init__(http, settings, site_id=site)
        name, base = SITES.get(site, SITES["yande"])
        self.name = name
        self.base_url = base

    # -- search ----------------------------------------------------------
    def search(self, query: SearchQuery) -> GalleryPage:
        tags = self._build_tags(query)
        plain = [token for token in tags.split() if token and not token.startswith("-")]
        if len(plain) > 6:
            raise InvalidQuery(f"{self.name} 匿名浏览最多 6 个标签，请减少标签数量")
        return self._fetch_posts(tags, max(1, int(query.page)))

    def _fetch_posts(self, tags: str, page: int) -> GalleryPage:
        data = self.http.get_json(
            self.id,
            f"{self.base_url}/post.json",
            params={"tags": tags, "page": page, "limit": 40},
            referer=self.referer,
            timeout=(4.0, 12.0),
        )
        if isinstance(data, dict):
            data = data.get("posts") or data.get("data") or []
        posts = tuple(self._post(item) for item in (data or []) if isinstance(item, dict))
        return GalleryPage(
            posts=posts,
            page=page,
            has_more=len(posts) >= 40,
            total=0,
        )

    # -- popular ---------------------------------------------------------
    def popular(self, query: SearchQuery) -> GalleryPage:
        kind = (query.sort or "popular").lower()
        if kind == "score":
            tags = self._build_tags(query)
            if "order:" not in tags:
                tags = f"{tags} order:score".strip()
            return self._fetch_posts(tags, max(1, int(query.page)))
        period = query.period if query.period in PERIODS else "week"
        url = f"{self.base_url}/post/popular_by_{period}.json"
        try:
            data = self.http.get_json(
                self.id, url, referer=self.referer, timeout=(4.0, 12.0)
            )
        except NetworkError:
            # The dateless "popular_by_*" endpoint is occasionally unavailable;
            # fall back to the score-ordered list so the ranking entry still works.
            tags = self._build_tags(query)
            if "order:" not in tags:
                tags = f"{tags} order:score".strip()
            try:
                return self._fetch_posts(tags, max(1, int(query.page)))
            except NetworkError as exc:
                raise CapabilityUnavailable(
                    f"{self.name} 的榜单暂时不可用：{exc}"
                ) from exc
        if isinstance(data, dict):
            data = data.get("posts") or data.get("data") or []
        if not isinstance(data, list):
            raise CapabilityUnavailable(f"{self.name} 的榜单接口返回异常")
        posts = tuple(self._post(item) for item in data if isinstance(item, dict))
        return GalleryPage(posts=posts, page=1, has_more=False, total=len(posts))

    # -- detail ----------------------------------------------------------
    def detail(self, post: GalleryPost) -> GalleryPost:
        try:
            data = self.http.get_json(
                self.id,
                f"{self.base_url}/post.json",
                params={
                    "api_version": 2,
                    "tags": f"id:{post.id}",
                    "include_tags": 1,
                },
                referer=self.referer,
                timeout=(4.0, 12.0),
            )
        except NetworkError:
            return post
        if isinstance(data, dict):
            data = data.get("posts") or data.get("data") or []
        if not isinstance(data, list) or not data:
            return post
        item = data[0]
        raw_tags = item.get("tags")
        tag_types: dict[str, str] = {}
        if isinstance(raw_tags, dict):
            tag_types = {str(k): str(v) for k, v in raw_tags.items()}
            tags = tuple(tag_types.keys())
        else:
            tags = tuple(split_tags(raw_tags)) or post.tags
        return post.with_details(
            tags=tags,
            tag_types=tag_types,
            file_url=str(item.get("file_url") or item.get("jpeg_url") or post.file_url),
            width=to_int(item.get("width"), post.width) or post.width,
            height=to_int(item.get("height"), post.height) or post.height,
            file_ext=str(item.get("file_ext") or post.file_ext),
        )

    # -- tag completion --------------------------------------------------
    def suggest_tags(self, prefix: str, limit: int = 10) -> list[str]:
        prefix = (prefix or "").strip()
        if not prefix:
            return []
        try:
            data = self.http.get_json(
                self.id,
                f"{self.base_url}/tag.json",
                params={"name": f"{prefix}*", "limit": max(1, int(limit))},
                referer=self.referer,
                timeout=(3.0, 10.0),
                retries=1,
            )
        except Exception:
            return []
        if not isinstance(data, list):
            return []
        result: list[str] = []
        for item in data:
            name = str((item or {}).get("name") or "").strip()
            if name and name not in result:
                result.append(name)
        return result

    # -- helpers ---------------------------------------------------------
    def _build_tags(self, query: SearchQuery) -> str:
        tags = self.normalize_tags(query.tags)
        if not has_rating_tag(tags) and self.effective_rating(query):
            tags = f"{tags} rating:safe".strip()
        return tags

    def _post(self, item: dict) -> GalleryPost:
        post_id = str(item.get("id") or "")
        raw_tags = item.get("tags")
        tags = split_tags(raw_tags)
        tag_types: dict[str, str] = {}
        if isinstance(raw_tags, dict):
            tag_types = {str(k): str(v) for k, v in raw_tags.items()}
        file_url = str(item.get("file_url") or item.get("jpeg_url") or "")
        preview = str(item.get("preview_url") or item.get("sample_url") or file_url)
        sample = str(item.get("sample_url") or item.get("jpeg_url") or file_url)
        return GalleryPost(
            site=self.id,
            id=post_id,
            preview_url=absolute_url(self.base_url, preview),
            sample_url=absolute_url(self.base_url, sample),
            file_url=absolute_url(self.base_url, file_url),
            width=to_int(item.get("width")),
            height=to_int(item.get("height")),
            file_ext=str(item.get("file_ext") or ext_from_url(file_url)),
            tags=tuple(tags),
            tag_types=tag_types,
            score=to_int(item.get("score")),
            rating=str(item.get("rating") or ("s" if self.safe_mode else "")),
            page_url=f"{self.base_url}/post/show/{post_id}",
            source=str(item.get("source") or ""),
        )
