"""wallhaven.cc adapter: official JSON API with an HTML listing fallback."""
from __future__ import annotations

import re

from ..errors import AdapterUnavailable, CapabilityUnavailable, NetworkError
from ..models import (
    Capabilities,
    GalleryPage,
    GalleryPost,
    PopularOption,
    SearchQuery,
)
from .base import SiteAdapter, absolute_url, ext_from_url, to_int

BASE = "https://wallhaven.cc"
API = f"{BASE}/api/v1"
PERIODS = ("day", "week", "month", "all")
_TOP_RANGE = {"day": "1d", "week": "1w", "month": "1M", "all": "1y"}
_RES_RE = re.compile(r"(\d+)\s*[x×]\s*(\d+)")


def _soup(html: str):
    try:
        from bs4 import BeautifulSoup
    except Exception as exc:  # pragma: no cover - dependency guard
        raise AdapterUnavailable(
            "缺少 beautifulsoup4 / lxml 依赖，请重新安装程序"
        ) from exc
    return BeautifulSoup(html, "lxml")


class WallhavenAdapter(SiteAdapter):
    capabilities = Capabilities(
        popular_options=(
            PopularOption("toplist", "热度榜", PERIODS),
            PopularOption("views", "浏览榜"),
            PopularOption("favorites", "收藏榜"),
        ),
        sort_options=(
            ("最新", "date_added"),
            ("热门", "hot"),
            ("浏览最多", "views"),
            ("收藏最多", "favorites"),
            ("随机", "random"),
        ),
        rating_filters=("safe", "all"),
        detail=True,
    )

    def __init__(self, http, settings=None, *, site: str = "wallhaven") -> None:
        super().__init__(http, settings, site_id=site)
        self.name = "Wallhaven"
        self.base_url = BASE

    # -- search ----------------------------------------------------------
    def search(self, query: SearchQuery) -> GalleryPage:
        params = self._params(query)
        sorting = query.sort or "date_added"
        params["sorting"] = sorting if sorting in {
            "date_added", "hot", "toplist", "random", "views", "favorites"
        } else "date_added"
        return self._api_page(query, params)

    # -- popular ---------------------------------------------------------
    def popular(self, query: SearchQuery) -> GalleryPage:
        kind = (query.sort or "toplist").lower()
        params = self._params(query)
        if kind == "views":
            params["sorting"] = "views"
        elif kind == "favorites":
            params["sorting"] = "favorites"
        else:
            period = query.period if query.period in PERIODS else "week"
            params["sorting"] = "toplist"
            params["topRange"] = _TOP_RANGE.get(period, "1w")
        return self._api_page(query, params)

    # -- detail ----------------------------------------------------------
    def detail(self, post: GalleryPost) -> GalleryPost:
        try:
            html = self.http.get_text(
                self.id,
                f"{BASE}/w/{post.id}",
                referer=self.referer,
                timeout=(4.0, 12.0),
            )
        except NetworkError:
            return post
        soup = _soup(html)
        tags = [
            link.get_text(strip=True)
            for link in soup.select("#tags li a.tagname")
            if link.get_text(strip=True)
        ]
        image = soup.select_one("#wallpaper")
        file_url = str((image.get("src") if image is not None else "") or "")
        width = post.width
        height = post.height
        if image is not None:
            width = to_int(image.get("data-wallpaper-width"), width) or width
            height = to_int(image.get("data-wallpaper-height"), height) or height
        if (not width or not height) and file_url:
            match = _RES_RE.search(soup.get_text(" ", strip=True))
            if match:
                width = width or to_int(match.group(1))
                height = height or to_int(match.group(2))
        return post.with_details(
            tags=tuple(tags) or post.tags,
            file_url=absolute_url(BASE, file_url) if file_url else post.file_url,
            width=width,
            height=height,
            file_ext=ext_from_url(file_url, post.file_ext) if file_url else post.file_ext,
        )

    # -- helpers ---------------------------------------------------------
    def _params(self, query: SearchQuery) -> dict[str, object]:
        purity = "100" if self.safe_mode and query.rating != "all" else "111"
        params: dict[str, object] = {
            "page": max(1, int(query.page)),
            "categories": "111",
            "purity": purity,
        }
        text = self.normalize_tags(query.tags)
        if text:
            # requests encodes spaces as "+" which wallhaven reads as AND.
            params["q"] = text
        return params

    def _api_page(self, query: SearchQuery, params: dict[str, object]) -> GalleryPage:
        try:
            data = self.http.get_json(
                self.id,
                f"{API}/search",
                params=params,
                referer=self.referer,
                timeout=(4.0, 12.0),
            )
        except NetworkError as exc:
            text = str(exc)
            if "HTTP 401" in text or "HTTP 403" in text:
                raise AdapterUnavailable(
                    "Wallhaven 拒绝访问：关闭安全模式后需要 API Key，"
                    "请重新开启安全模式"
                ) from exc
            fallback = self._search_html(query, params)
            if fallback.posts:
                return fallback
            raise
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            if isinstance(data, dict) and data.get("error"):
                raise AdapterUnavailable(f"Wallhaven 接口错误：{data.get('error')}")
            raise CapabilityUnavailable("Wallhaven 返回了异常数据")
        items = data.get("data") or []
        meta = data.get("meta") or {}
        current = to_int(meta.get("current_page"), int(query.page)) or int(query.page)
        last = to_int(meta.get("last_page"))
        posts = tuple(self._post(item) for item in items if isinstance(item, dict))
        return GalleryPage(
            posts=posts,
            page=current,
            has_more=(current < last) if last else len(posts) >= 24,
            total=to_int(meta.get("total")),
        )

    def _search_html(self, query: SearchQuery, params: dict[str, object]) -> GalleryPage:
        text = str(params.get("q") or "").strip()
        page = max(1, int(query.page))
        if text:
            url = f"{BASE}/search"
            query_params: dict[str, object] = {"q": text, "page": page}
        else:
            url = f"{BASE}/latest"
            query_params = {"page": page}
        try:
            html = self.http.get_text(
                self.id, url, params=query_params, referer=self.referer
            )
        except NetworkError:
            return GalleryPage(page=page, has_more=False)
        soup = _soup(html)
        figures = soup.select("#thumbs figure[data-wallpaper-id]")
        posts: list[GalleryPost] = []
        for figure in figures:
            post = self._parse_figure(figure)
            if post is not None:
                posts.append(post)
        return GalleryPage(
            posts=tuple(posts), page=page, has_more=len(posts) >= 24
        )

    def _parse_figure(self, figure) -> GalleryPost | None:
        post_id = str(figure.get("data-wallpaper-id") or "")
        if not post_id:
            return None
        match = _RES_RE.search(
            (figure.select_one(".wall-res").get_text(strip=True)
             if figure.select_one(".wall-res") is not None else "")
        )
        if not match:
            return None
        width = to_int(match.group(1))
        height = to_int(match.group(2))
        if not width or not height:
            return None
        classes = " ".join(figure.get("class") or [])
        if "thumb-nsfw" in classes:
            rating = "e"
        elif "thumb-sketchy" in classes:
            rating = "q"
        else:
            rating = "s"
        file_ext = "png" if figure.select_one(".png") is not None else "jpg"
        is_widescreen = abs(width / height - 16 / 9) < 0.01
        preview = thumb_url(post_id, "lg" if is_widescreen else "orig")
        link = figure.select_one("a.preview")
        page_url = str((link.get("href") if link is not None else "") or f"{BASE}/w/{post_id}")
        return GalleryPost(
            site=self.id,
            id=post_id,
            preview_url=preview,
            sample_url=original_url(post_id, file_ext),
            file_url=original_url(post_id, file_ext),
            width=width,
            height=height,
            file_ext=file_ext,
            tags=(),
            rating=rating,
            page_url=page_url,
        )

    def _post(self, item: dict) -> GalleryPost:
        post_id = str(item.get("id") or "")
        width = to_int(item.get("dimension_x"))
        height = to_int(item.get("dimension_y"))
        file_url = str(item.get("path") or "")
        thumbs = item.get("thumbs") or {}
        if not isinstance(thumbs, dict):
            thumbs = {}
        is_widescreen = bool(width and height and abs(width / height - 16 / 9) < 0.01)
        preview = str(
            thumbs.get("large" if is_widescreen else "original")
            or thumbs.get("large")
            or thumbs.get("original")
            or thumbs.get("small")
            or ""
        )
        purity = str(item.get("purity") or "").lower()
        rating = {"sfw": "s", "sketchy": "q", "nsfw": "e"}.get(purity, "")
        return GalleryPost(
            site=self.id,
            id=post_id,
            preview_url=absolute_url(BASE, preview),
            sample_url=absolute_url(BASE, file_url),
            file_url=absolute_url(BASE, file_url),
            width=width,
            height=height,
            file_ext=ext_from_url(file_url, "jpg"),
            tags=(),
            rating=rating,
            page_url=str(item.get("url") or f"{BASE}/w/{post_id}"),
            source=str(item.get("source") or ""),
        )


def thumb_url(post_id: str, kind: str) -> str:
    return f"https://th.wallhaven.cc/{kind}/{post_id[:2]}/{post_id}.jpg"


def original_url(post_id: str, ext: str) -> str:
    return f"https://w.wallhaven.cc/full/{post_id[:2]}/wallhaven-{post_id}.{ext}"
