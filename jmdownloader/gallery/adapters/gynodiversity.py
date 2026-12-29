"""gynodiversity.com gallery adapter.

The site's current frontend (``/assets/gallery.js``) fetches a per-view JSON
catalogue from ``/api/gallery/catalogue?view=VA`` and performs sorting,
requires-filtering, random sampling and paging locally.  Images are served
from ``/images/thumb/<key>`` and ``/images/view/<key>`` behind a 24-hour
``__Host-gd_until`` access cookie obtained from ``/gallery-access``.

This adapter is intentionally not listed in the regular multi-site gallery:
it has its own navigation module because its filters and viewer differ from
the booru-style sites.
"""
from __future__ import annotations

import math
import time
from typing import Any, Iterable

from ..errors import AdapterUnavailable
from ..models import (
    Capabilities,
    GalleryImage,
    GalleryPage,
    GalleryPost,
    SearchQuery,
)
from .base import SiteAdapter, to_int

BASE = "https://gynodiversity.com"
API_CATALOGUE = f"{BASE}/api/gallery/catalogue"
API_CONTRIBUTOR = f"{BASE}/api/gallery/contributor"
THUMB_URL = f"{BASE}/images/thumb/"
VIEW_URL = f"{BASE}/images/view/"
GALLERY_URL = f"{BASE}/gallery"
ACCESS_URL = f"{BASE}/gallery-access"

VIEW_CODES = ("VA", "VF", "VP")
VIEW_NAMES = {"VA": "Recumbent", "VF": "Standing", "VP": "Vestibule"}
VIEW_LABELS_CN = {"VA": "躺式", "VF": "站立", "VP": "前厅"}
VIEW_ORDER = {code: index for index, code in enumerate(VIEW_CODES)}
VIEW_SIZES = (12, 24, 48, 96)
VIEW_SORTS = ("newest", "oldest", "random")

# Cookie names that prove the /gallery-access Turnstile gate was passed.
ACCESS_COOKIE_NAMES = ("__Host-gd_until",)
CATALOGUE_TTL = 300.0


def _view_code(value: Any) -> str:
    code = str(value or "").strip().upper()
    return code if code in VIEW_NAMES else ""


class GynodiversityAdapter(SiteAdapter):
    id = "gynodiversity"
    name = "多样性"
    base_url = BASE
    capabilities = Capabilities(
        search=True,
        popular_options=(),
        sort_options=(
            ("最新发布", "newest"),
            ("最早发布", "oldest"),
            ("随机选择", "random"),
        ),
        rating_filters=(),
        detail=False,
        max_page=None,
        tag_suggest=False,
    )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._catalogues: dict[str, tuple[list[dict[str, Any]], float]] = {}

    @property
    def referer(self) -> str:
        return GALLERY_URL

    @property
    def verification_url(self) -> str:
        # The real gate is /gallery-access: an agreement checkbox plus a
        # Cloudflare Turnstile widget that sets __Host-gd_until for 24 hours.
        return ACCESS_URL

    def _catalogue(self, view: str) -> list[dict[str, Any]]:
        cached = self._catalogues.get(view)
        now = time.monotonic()
        if cached is not None and cached[1] > now:
            return cached[0]
        data = self.http.get_json(
            self.id,
            API_CATALOGUE,
            params={"view": view},
            referer=GALLERY_URL,
            timeout=(8.0, 28.0),
            retries=1,
        )
        if not isinstance(data, list):
            raise AdapterUnavailable("多样性目录接口返回了异常数据")
        rows = [row for row in data if isinstance(row, dict) and row.get("key")]
        if not rows:
            raise AdapterUnavailable("多样性目录为空")
        self._catalogues[view] = (rows, now + CATALOGUE_TTL)
        return rows

    def search(self, query: SearchQuery) -> GalleryPage:
        view = _view_code(query.view) or "VA"
        page = max(1, int(query.page or 1))
        size = int(query.size or 0)
        if size not in VIEW_SIZES:
            size = 24
        order = str(query.sort or "").strip().lower()
        if order not in VIEW_SORTS:
            order = "newest"
        requires = self._normalize_requires(query.requires, view)
        rows = self._catalogue(view)
        contributors = len(
            {str(row.get("key") or "").split("_", 1)[0] for row in rows}
        )
        matches = [
            row
            for row in rows
            if all(
                any(
                    _view_code(shot.get("view")) == required
                    for shot in (row.get("shots") or [])
                    if isinstance(shot, dict)
                )
                for required in requires
            )
        ]
        total = len(matches)
        page = min(page, max(1, math.ceil(total / size)))
        if order == "newest":
            matches.reverse()
        elif order == "random":
            page = 1
            seed = max(0, int(query.seed or 0)) & 0xFFFFFFFF
            for index in range(min(total, size)):
                seed = (1664525 * seed + 1013904223) & 0xFFFFFFFF
                peer = index + seed % (total - index)
                matches[index], matches[peer] = matches[peer], matches[index]

        raw_items = matches[(page - 1) * size : page * size]
        posts: list[GalleryPost] = []
        for item in raw_items:
            post = self._make_post(item, view)
            if post is not None:
                posts.append(post)
        return GalleryPage(
            posts=tuple(posts),
            page=page,
            has_more=bool(posts) and page * size < total,
            total=total,
            contributors=contributors,
        )

    def contributor(self, contributor_id: str) -> list[GalleryPost]:
        """All published entries for one contributor (used by contributor links)."""
        contributor_id = str(contributor_id or "").strip().lower()
        if not contributor_id:
            return []
        data = self.http.get_json(
            self.id,
            API_CONTRIBUTOR,
            params={"id": contributor_id},
            referer=GALLERY_URL,
            timeout=(8.0, 28.0),
            retries=1,
        )
        raw_items = data.get("items") if isinstance(data, dict) else data
        if not isinstance(raw_items, list):
            return []
        posts: list[GalleryPost] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            post = self._make_post(item)
            if post is not None:
                posts.append(post)
        return posts

    @staticmethod
    def _normalize_requires(values: Iterable[str] | None, main_view: str) -> list[str]:
        result: list[str] = []
        for value in values or ():
            code = _view_code(value)
            if not code or code == main_view or code in result:
                continue
            result.append(code)
        result.sort(key=lambda code: VIEW_ORDER[code])
        return result

    def _make_post(
        self, item: dict[str, Any], requested_view: str = ""
    ) -> GalleryPost | None:
        primary_key = str(item.get("key") or "").strip()
        if not primary_key:
            return None
        raw_shots = item.get("shots")
        shots: list[dict[str, str]] = []
        if isinstance(raw_shots, list):
            for raw in raw_shots:
                if not isinstance(raw, dict):
                    continue
                key = str(raw.get("key") or "").strip()
                code = _view_code(raw.get("view"))
                if key and code:
                    shots.append({"key": key, "view": code})
        if not any(shot["key"] == primary_key for shot in shots):
            code = _view_code(requested_view)
            if not code:
                stem = primary_key.rsplit("_", 1)
                code = _view_code(stem[1].split(".", 1)[0]) if len(stem) == 2 else ""
            shots.insert(
                0,
                {"key": primary_key, "view": code or "VA"},
            )

        images = tuple(
            GalleryImage(
                key=shot["key"],
                view=shot["view"],
                preview_url=THUMB_URL + shot["key"],
                sample_url=VIEW_URL + shot["key"],
                file_url=VIEW_URL + shot["key"],
                file_ext="webp",
                media_type="image",
            )
            for shot in shots
        )
        primary_image = next(
            (image for image in images if image.key == primary_key),
            images[0],
        )
        contributor_id = primary_key.split("_", 1)[0]
        view_names = []
        for shot in shots:
            label = VIEW_LABELS_CN.get(shot["view"], "")
            if label and label not in view_names:
                view_names.append(label)
        return GalleryPost(
            site=self.id,
            id=primary_key,
            preview_url=primary_image.preview_url,
            sample_url=primary_image.file_url,
            file_url=primary_image.file_url,
            file_ext="webp",
            tags=tuple(view_names),
            tag_types={name: "general" for name in view_names},
            rating="e",
            page_url=f"{GALLERY_URL}?contributor={contributor_id}",
            source=contributor_id,
            images=images,
        )
