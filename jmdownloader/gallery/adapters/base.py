"""Shared adapter protocol and small parsing helpers."""
from __future__ import annotations

import abc
import re
from urllib.parse import urljoin, urlsplit

from ..errors import CapabilityUnavailable
from ..http import HttpClient
from ..models import Capabilities, GalleryPage, GalleryPost, SearchQuery

_EXT_RE = re.compile(r"\.([a-zA-Z0-9]{2,5})(?:$|[?#])")
_RATING_RE = re.compile(r"(?:^|\s)rating:(\w+)", re.IGNORECASE)


def absolute_url(base: str, value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    if value.startswith("//"):
        return "https:" + value
    if value.startswith("http://") or value.startswith("https://"):
        return value
    return urljoin(base, value)


def split_tags(value: object) -> list[str]:
    if isinstance(value, dict):
        return [str(key) for key in value.keys()]
    if isinstance(value, (list, tuple, set)):
        result: list[str] = []
        for item in value:
            text = str(item or "").strip()
            if text and text not in result:
                result.append(text)
        return result
    text = str(value or "").strip()
    if not text:
        return []
    return [part for part in re.split(r"\s+", text) if part]


def to_int(value: object, default: int = 0) -> int:
    try:
        return int(float(str(value)))
    except Exception:
        return default


def ext_from_url(url: str, default: str = "jpg") -> str:
    try:
        suffix = (urlsplit(url).path.rsplit(".", 1)[-1] or "").lower()
    except Exception:
        suffix = ""
    if suffix in (
        "jpg",
        "jpeg",
        "png",
        "gif",
        "webp",
        "bmp",
        "avif",
        "mp4",
        "webm",
        "mov",
        "m4v",
    ):
        return "jpg" if suffix == "jpeg" else suffix
    match = _EXT_RE.search(url or "")
    if match:
        value = match.group(1).lower()
        if value in (
            "jpg",
            "jpeg",
            "png",
            "gif",
            "webp",
            "bmp",
            "avif",
            "mp4",
            "webm",
            "mov",
            "m4v",
        ):
            return "jpg" if value == "jpeg" else value
    return default


def has_rating_tag(tags: str) -> bool:
    return bool(_RATING_RE.search(tags or ""))


class SiteAdapter(abc.ABC):
    """One site. Instances are stateless; cookies live in ``HttpClient``."""

    id: str = ""
    name: str = ""
    base_url: str = ""
    capabilities: Capabilities = Capabilities()
    override: bool = False

    def __init__(self, http: HttpClient, settings=None, *, site_id: str | None = None) -> None:
        self.http = http
        self.settings = settings
        if site_id:
            self.id = site_id

    # -- to implement ----------------------------------------------------
    @abc.abstractmethod
    def search(self, query: SearchQuery) -> GalleryPage:
        ...

    def popular(self, query: SearchQuery) -> GalleryPage:
        raise CapabilityUnavailable(f"{self.name} 暂不支持榜单")

    def detail(self, post: GalleryPost) -> GalleryPost:
        return post

    def suggest_tags(self, prefix: str, limit: int = 10) -> list[str]:
        return []

    # -- shared ----------------------------------------------------------
    @property
    def safe_mode(self) -> bool:
        if self.settings is None:
            return True
        return bool(self.settings.get("gallery_safe_mode", True))

    @property
    def referer(self) -> str:
        return f"{self.base_url}/"

    def normalize_tags(self, text: str) -> str:
        return " ".join(str(text or "").split())

    def effective_rating(self, query: SearchQuery) -> str:
        """Return the rating filter to append (empty = no filter)."""
        if query.rating == "all":
            return ""
        return "safe" if self.safe_mode else ""

    def post_url(self, post_id: str) -> str:
        return self.base_url

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<{type(self).__name__} id={self.id!r}>"
