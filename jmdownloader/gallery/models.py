"""Unified data model for the multi-site gallery."""
from __future__ import annotations

from dataclasses import dataclass, field, replace


@dataclass(frozen=True, slots=True)
class GalleryImage:
    """One image or video inside a multi-media gallery post."""

    preview_url: str = ""
    sample_url: str = ""
    file_url: str = ""
    width: int = 0
    height: int = 0
    file_ext: str = "jpg"
    file_size: int = 0
    media_type: str = "image"
    embed_url: str = ""
    # Optional identity used by galleries that expose several related shots
    # of one subject.  Existing sites leave these empty.
    key: str = ""
    view: str = ""

    @property
    def is_video(self) -> bool:
        return self.media_type.lower() == "video" or self.file_ext.lower() in {
            "mp4",
            "webm",
            "mov",
            "m4v",
        }


@dataclass(frozen=True, slots=True)
class GalleryPost:
    """One work on any supported booru-style site."""

    site: str
    id: str
    title: str = ""
    preview_url: str = ""
    sample_url: str = ""
    file_url: str = ""
    width: int = 0
    height: int = 0
    file_ext: str = "jpg"
    tags: tuple[str, ...] = ()
    tag_types: dict[str, str] = field(default_factory=dict)
    score: int = 0
    rating: str = "s"
    page_url: str = ""
    source: str = ""
    preview_width: int = 0
    preview_height: int = 0
    sample_width: int = 0
    sample_height: int = 0
    file_size: int = 0
    sample_size: int = 0
    preview_size: int = 0
    images: tuple[GalleryImage, ...] = ()

    @property
    def album_count(self) -> int:
        return len(self.images)

    @property
    def is_album(self) -> bool:
        return len(self.images) > 1

    @property
    def aspect(self) -> float:
        if self.width > 0 and self.height > 0:
            ratio = self.width / self.height
        else:
            ratio = 0.75
        return max(0.25, min(4.0, ratio))

    @property
    def key(self) -> str:
        return f"{self.site}:{self.id}"

    def with_details(
        self,
        *,
        tags: tuple[str, ...] | None = None,
        tag_types: dict[str, str] | None = None,
        file_url: str | None = None,
        width: int | None = None,
        height: int | None = None,
        file_ext: str | None = None,
    ) -> "GalleryPost":
        return replace(
            self,
            tags=self.tags if tags is None else tuple(tags),
            tag_types=self.tag_types if tag_types is None else dict(tag_types),
            file_url=self.file_url if file_url is None else file_url,
            width=self.width if width is None else int(width),
            height=self.height if height is None else int(height),
            file_ext=self.file_ext if file_ext is None else file_ext,
        )

    def with_images(self, images: tuple[GalleryImage, ...]) -> "GalleryPost":
        return replace(self, images=tuple(images))


@dataclass(frozen=True, slots=True)
class GalleryPage:
    posts: tuple[GalleryPost, ...] = ()
    page: int = 1
    has_more: bool = False
    total: int = 0
    contributors: int = 0


@dataclass(frozen=True, slots=True)
class SearchQuery:
    tags: str = ""
    page: int = 1
    rating: str = "safe"  # safe / all
    sort: str = ""
    period: str = "week"  # day / week / month / all
    # Gynodiversity-style view filtering.  Other adapters ignore these.
    view: str = ""
    requires: tuple[str, ...] = ()
    size: int = 0
    seed: int = 0


@dataclass(frozen=True, slots=True)
class PopularOption:
    """One ranking entry exposed by a site (optionally with periods)."""

    key: str
    label: str
    periods: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Capabilities:
    search: bool = True
    popular_options: tuple[PopularOption, ...] = ()
    sort_options: tuple[tuple[str, str], ...] = ()
    rating_filters: tuple[str, ...] = ("safe", "all")
    max_page: int | None = None
    tag_suggest: bool = False
    detail: bool = False

    @property
    def popular_periods(self) -> tuple[str, ...]:
        seen: list[str] = []
        for option in self.popular_options:
            for period in option.periods:
                if period not in seen:
                    seen.append(period)
        return tuple(seen)


@dataclass(slots=True)
class FetchResult:
    """Worker result wrapper: errors never escape into workers._friendly_error."""

    page: GalleryPage | None = None
    error: str = ""
    challenge: bool = False
    capability: bool = False
    url: str = ""

    @property
    def ok(self) -> bool:
        return self.page is not None and not self.error


@dataclass(slots=True)
class BatchResult:
    """A waterfall batch (at most 40 cards) plus the next adapter page."""

    posts: list[GalleryPost] = field(default_factory=list)
    next_page: int = 1
    has_more: bool = False
    total: int = 0
    error: str = ""
    challenge: bool = False
    capability: bool = False
    url: str = ""

    @property
    def ok(self) -> bool:
        return not self.error


PERIOD_LABELS = {
    "day": "日榜",
    "week": "周榜",
    "month": "月榜",
    "all": "总榜",
}
