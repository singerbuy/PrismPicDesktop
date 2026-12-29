"""Plain data objects shared between services and the UI."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class AlbumSummary:
    id: str
    title: str
    author: str = ""
    tags: list[str] = field(default_factory=list)
    category: str = ""
    category_sub: str = ""
    cover_url: str = ""
    likes: int = 0
    is_favorite: bool = False
    update_at: str = ""
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def display_title(self) -> str:
        return self.title.strip() or f"JM {self.id}"

    @property
    def display_author(self) -> str:
        return self.author.strip() or "未知作者"


@dataclass
class ChapterInfo:
    photo_id: str
    index: int
    name: str

    @property
    def display_name(self) -> str:
        title = self.name.strip()
        if not title:
            return f"第 {self.index} 话"
        return title

    @property
    def label(self) -> str:
        return f"第 {self.index} 话  {self.display_name}"


@dataclass
class AlbumDetail:
    id: str
    title: str
    author: str = ""
    authors: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    description: str = ""
    page_count: int = 0
    likes: str = ""
    views: str = ""
    pub_date: str = ""
    update_date: str = ""
    chapters: list[ChapterInfo] = field(default_factory=list)
    cover_url: str = ""
    is_favorite: bool = False
    comment_count: int = 0

    @property
    def display_title(self) -> str:
        return self.title.strip() or f"JM {self.id}"

    @property
    def display_author(self) -> str:
        return self.author.strip() or "未知作者"

    @property
    def chapter_count(self) -> int:
        return len(self.chapters)

    def to_summary(self) -> AlbumSummary:
        return AlbumSummary(
            id=self.id,
            title=self.title,
            author=self.author,
            tags=list(self.tags),
            cover_url=self.cover_url,
            likes=_to_int(self.likes),
        )


@dataclass
class SearchResult:
    albums: list[AlbumSummary] = field(default_factory=list)
    total: int = 0
    page: int = 1
    page_count: int = 1
    query: str = ""
    single_album_id: str = ""


@dataclass
class FavoriteFolder:
    id: str
    name: str


@dataclass
class FavoritesPage:
    albums: list[AlbumSummary] = field(default_factory=list)
    folders: list[FavoriteFolder] = field(default_factory=list)
    total: int = 0
    page: int = 1
    page_count: int = 1


@dataclass
class UserProfile:
    uid: str = ""
    username: str = ""
    avatar_url: str = ""
    album_favorites: int = 0
    level_name: str = ""
    coin: int = 0

    @property
    def display_name(self) -> str:
        return self.username.strip() or "JM 用户"

    @property
    def initial(self) -> str:
        name = self.display_name
        return name[:1].upper() if name else "J"


@dataclass
class AlbumComment:
    """One JM album comment with its nested replies."""

    comment_id: str = ""
    album_id: str = ""
    user_id: str = ""
    parent_comment_id: str = ""
    content: str = ""
    username: str = ""
    nickname: str = ""
    is_spoiler: bool = False
    created_at: Any = None
    likes: int | None = None
    replies: list["AlbumComment"] = field(default_factory=list)

    @property
    def display_author(self) -> str:
        return (self.nickname or self.username or "").strip() or "匿名用户"

    def is_mine(self, user_id: str, username: str = "") -> bool:
        if user_id and self.user_id and str(user_id) == str(self.user_id):
            return True
        return bool(
            username
            and self.username
            and str(username).casefold() == str(self.username).casefold()
        )


@dataclass
class CommentPage:
    comments: list[AlbumComment] = field(default_factory=list)
    total: int = 0
    page: int = 1
    page_count: int = 1
    comment_count: int = 0


@dataclass
class CheckinResult:
    status: str = "error"  # checked_in / already_checked_in
    code: int = -1
    message: str = ""

    @property
    def already_checked_in(self) -> bool:
        return self.status == "already_checked_in"


def _to_int(value: Any) -> int:
    if isinstance(value, int):
        return value
    text = str(value or "").strip().upper()
    if not text:
        return 0
    try:
        if text.endswith("K"):
            return int(float(text[:-1]) * 1000)
        if text.endswith("M"):
            return int(float(text[:-1]) * 1_000_000)
        return int(float(text))
    except Exception:
        return 0
