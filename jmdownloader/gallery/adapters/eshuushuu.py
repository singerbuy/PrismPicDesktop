"""e-shuushuu.net adapter.

The site is a SvelteKit app.  Its ``__data.json`` endpoint returns a flattened
reference table; image objects and their tag/user references are resolved by
index.  The endpoint already provides the thumbnail, medium and full-size URLs
plus original dimensions and file size.
"""
from __future__ import annotations

import re
from typing import Any

from ..errors import CapabilityUnavailable, NetworkError
from ..models import Capabilities, GalleryPage, GalleryPost, SearchQuery
from .base import SiteAdapter, to_int

BASE = "https://e-shuushuu.net"
DATA_URL = f"{BASE}/__data.json"
PER_PAGE = 20
_TAG_ID_RE = re.compile(r"#(\d+)")
_TAG_TYPES = {
    "Artist": "artist",
    "Source": "copyright",
    "Character": "character",
}


class EshuushuuAdapter(SiteAdapter):
    id = "eshuushuu"
    name = "e-shuushuu"
    base_url = BASE
    capabilities = Capabilities(
        rating_filters=("safe", "all"),
        detail=False,
        max_page=0,
        tag_suggest=False,
    )

    def __init__(self, http, settings=None, *, site: str = "eshuushuu") -> None:
        super().__init__(http, settings, site_id=site)
        self.name = "e-shuushuu"
        self.base_url = BASE

    def search(self, query: SearchQuery) -> GalleryPage:
        page = max(1, int(query.page))
        params: dict[str, Any] = {"page": page}
        match = _TAG_ID_RE.search(self.normalize_tags(query.tags))
        if match:
            params["tags"] = match.group(1)
        try:
            payload = self.http.get_json(
                self.id,
                DATA_URL,
                params=params,
                referer=self.referer,
                timeout=(6.0, 20.0),
            )
        except NetworkError as exc:
            raise CapabilityUnavailable(
                f"e-shuushuu 接口暂时不可用：{exc}"
            ) from exc
        data = self._data(payload)
        if data is None:
            raise CapabilityUnavailable("e-shuushuu 返回了异常数据")
        meta = data[0] if data and isinstance(data[0], dict) else {}
        refs = self._resolve(data, meta.get("images"))
        if not isinstance(refs, list):
            refs = []
        posts: list[GalleryPost] = []
        for ref in refs:
            schema = self._resolve(data, ref)
            if not isinstance(schema, dict) or not schema.get("image_id"):
                continue
            post = self._post(data, schema)
            if post is None:
                continue
            if self.safe_mode and query.rating != "all" and post.rating != "s":
                continue
            posts.append(post)
        total = to_int(self._resolve(data, meta.get("total")))
        per_page = to_int(self._resolve(data, meta.get("per_page")), PER_PAGE)
        per_page = per_page if per_page > 0 else PER_PAGE
        max_pages = (total + per_page - 1) // per_page if total else 0
        return GalleryPage(
            posts=tuple(posts),
            page=page,
            has_more=bool(max_pages and page < max_pages),
            total=total,
        )

    @staticmethod
    def _data(payload: Any) -> list | None:
        if not isinstance(payload, dict):
            return None
        nodes = payload.get("nodes")
        if not isinstance(nodes, list) or len(nodes) < 2:
            return None
        node = nodes[1]
        if not isinstance(node, dict):
            return None
        data = node.get("data")
        return data if isinstance(data, list) else None

    @staticmethod
    def _resolve(data: list, value: Any) -> Any:
        if isinstance(value, int) and not isinstance(value, bool):
            if 0 <= value < len(data):
                return data[value]
        return value

    def _post(self, data: list, schema: dict) -> GalleryPost | None:
        def field(name: str) -> Any:
            return self._resolve(data, schema.get(name))

        image_id = field("image_id")
        url = str(field("url") or "").strip()
        thumbnail = str(field("thumbnail_url") or "").strip()
        medium = str(field("medium_url") or "").strip()
        if not image_id or not url:
            return None
        tags: list[str] = []
        tag_types: dict[str, str] = {}
        raw_tags = field("tags")
        if isinstance(raw_tags, list):
            for ref in raw_tags:
                tag_data = self._resolve(data, ref)
                if not isinstance(tag_data, dict):
                    continue
                name = str(self._resolve(data, tag_data.get("title")) or "").strip()
                if not name:
                    continue
                type_name = str(
                    self._resolve(data, tag_data.get("type_name")) or ""
                ).strip()
                tags.append(name)
                tag_types[name] = _TAG_TYPES.get(type_name, "general")
        ext = str(field("ext") or "jpg").lstrip(".").lower()
        if ext == "jpeg":
            ext = "jpg"
        rating_value = to_int(field("rating"))
        return GalleryPost(
            site=self.id,
            id=str(image_id),
            preview_url=thumbnail,
            sample_url=medium,
            file_url=url,
            width=to_int(field("width")),
            height=to_int(field("height")),
            file_ext=ext,
            tags=tuple(tags),
            tag_types=tag_types,
            score=0,
            rating="s" if rating_value <= 0 else "q",
            page_url=f"{BASE}/images/{image_id}",
            file_size=to_int(field("filesize")),
        )
