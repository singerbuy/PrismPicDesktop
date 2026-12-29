"""Application-wide constants and paths."""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

APP_NAME = "PrismPic"
APP_NAME_EN = "PrismPic"
APP_DISPLAY_NAME = "棱镜图库"
APP_VERSION = "1.0.0"
ORG_NAME = "PrismPic"

# GitHub Releases feed used by the built-in update checker.
# Public repository only: no token or credential is shipped in the client.
UPDATE_REPO = "singerbuy/PrismPicDesktop"
UPDATE_LATEST_API = f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest"
UPDATE_RELEASES_URL = f"https://github.com/{UPDATE_REPO}/releases/latest"


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

def _portable_data_dir() -> Path | None:
    """Return a local data directory for the portable/green build.

    The packaged green build ships a ``portable.txt`` marker next to the
    executable.  Its presence keeps settings, history and caches inside the
    program folder so the whole directory can be moved to another PC or a USB
    drive.  Deleting the marker restores the normal ``%APPDATA%`` location.
    """
    try:
        base = Path(sys.executable).resolve().parent
    except Exception:
        base = Path.cwd()
    for marker in ("portable.txt", "PrismPic.portable"):
        try:
            if (base / marker).exists():
                return base / "PrismPicData"
        except Exception:
            continue
    return None


def _data_home() -> Path:
    """Pick the first writable application data directory.

    A normal installation uses ``%APPDATA%\\PrismPic``.  If that
    location is blocked (corporate policy, Controlled Folder Access, a
    read-only portable build, …), try a portable ``data`` folder next to the
    executable and finally the system temp directory.  The software remains
    usable even when none of them is writable.
    """
    override = os.environ.get("JM_DATA_DIR")
    candidates: list[Path] = []
    if override:
        candidates.append(Path(override).expanduser())
    portable = _portable_data_dir()
    if portable is not None:
        candidates.append(portable)
    base = os.environ.get("APPDATA") or os.environ.get("LOCALAPPDATA")
    if base:
        candidates.append(Path(base) / "PrismPic")
    try:
        candidates.append(Path(sys.executable).resolve().parent / "PrismPicData")
    except Exception:
        pass
    candidates.append(Path.cwd() / "PrismPicData")
    candidates.append(Path(tempfile.gettempdir()) / "PrismPic")
    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            probe = candidate / ".write_test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            return candidate
        except Exception:
            continue
    return Path(tempfile.gettempdir()) / "PrismPic"


DATA_DIR = _data_home()
CACHE_DIR = DATA_DIR / "cache"
COVER_CACHE_DIR = CACHE_DIR / "covers"
LOG_DIR = DATA_DIR / "logs"
SETTINGS_FILE = DATA_DIR / "settings.json"
HISTORY_FILE = DATA_DIR / "history.json"
RANKING_CACHE_FILE = CACHE_DIR / "ranking.json"
SESSION_FILE = DATA_DIR / "session.json"
LOCAL_FAVORITES_FILE = DATA_DIR / "local_favorites.json"

# Multi-site gallery ---------------------------------------------------------
GALLERY_DIR = DATA_DIR / "gallery"
GALLERY_RULES_DIR = GALLERY_DIR / "rules"
GALLERY_COOKIE_FILE = GALLERY_DIR / "cookies.json"
GALLERY_HISTORY_FILE = GALLERY_DIR / "history.json"
GALLERY_WEBENGINE_DIR = GALLERY_DIR / "webengine"
GALLERY_TMP_DIR = CACHE_DIR / "gallery" / "tmp"
GALLERY_MEDIA_DIR = CACHE_DIR / "gallery" / "media"
GALLERY_THUMB_DIR = CACHE_DIR / "gallery" / "thumbs"
GALLERY_UPSCALE_DIR = CACHE_DIR / "gallery" / "upscaled"
GALLERY_UPSTREAM_DIR = GALLERY_DIR / "upstream"
GALLERY_ROUTE_CACHE = CACHE_DIR / "gallery_routes.json"
TAG_DICT_FILE = DATA_DIR / "all_tags_cn.json"


def ensure_dirs() -> None:
    for path in (
        DATA_DIR,
        CACHE_DIR,
        COVER_CACHE_DIR,
        LOG_DIR,
        GALLERY_DIR,
        GALLERY_RULES_DIR,
        GALLERY_TMP_DIR,
        GALLERY_MEDIA_DIR,
        GALLERY_THUMB_DIR,
    ):
        try:
            path.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass


def default_download_dir() -> Path:
    # Keep downloads off the system drive by default.  The user can still
    # choose any directory in Settings.
    return Path("E:/jm下载")


def default_gallery_download_dir() -> Path:
    return Path("E:/图库下载")


def resource_path(relative: str) -> Path:
    """Resolve a bundled resource both in source and PyInstaller builds."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return base / relative


# ---------------------------------------------------------------------------
# Domain model / display constants
# ---------------------------------------------------------------------------

FORMATS = {
    "zip": {
        "title": "ZIP 压缩包",
        "short": "ZIP",
        "desc": "每章打包为一个 ZIP，便于收藏与传输",
        "icon": "zip",
    },
    "pdf": {
        "title": "PDF 电子书",
        "short": "PDF",
        "desc": "每章合并为一份 PDF，阅读器直接打开",
        "icon": "pdf",
    },
    "images": {
        "title": "原图图片",
        "short": "图片",
        "desc": "保留原始图片格式，不压缩不合并",
        "icon": "image",
    },
}

CATEGORIES = [
    {"id": "0", "name": "全部", "api": "0", "icon": "grid", "color": "#E8843C"},
    {"id": "doujin", "name": "同人", "api": "doujin", "icon": "sparkles", "color": "#F0A060"},
    {"id": "single", "name": "单本", "api": "single", "icon": "book", "color": "#C98A1E"},
    {"id": "short", "name": "短篇", "api": "short", "icon": "list", "color": "#D98A52"},
    {"id": "hanman", "name": "韩漫", "api": "hanman", "icon": "fire", "color": "#C98A1E"},
    {"id": "meiman", "name": "美漫", "api": "meiman", "icon": "shield", "color": "#47D7A1"},
    {"id": "cosplay", "name": "Cosplay", "api": "another_cosplay", "icon": "star", "color": "#E8843C"},
    {"id": "3d", "name": "3D", "api": "another_3d", "icon": "grid", "color": "#4F9A73"},
    {"id": "another", "name": "其他", "api": "another", "icon": "folder", "color": "#8C6B5A"},
]

SORT_OPTIONS = [
    ("最新更新", "mr"),
    ("人气最高", "mv"),
    ("收藏最多", "tf"),
    ("评论最多", "md"),
]

TIME_OPTIONS = [
    ("全部时间", "a"),
    ("今日", "t"),
    ("本周", "w"),
    ("本月", "m"),
]

SEARCH_TYPE_TAG = 3

SEARCH_TYPES = [
    ("综合", 0),
    ("标签", SEARCH_TYPE_TAG),
    ("作者", 2),
]

# The search page exposes the same choice set as the category catalog.  The
# labels stay identical to ``CATEGORIES`` while ``query`` maps a label to the
# tag understood by the JM search API ("单本" is catalogued as "單行本").
_TAG_QUERY_ALIASES = {
    "single": "單行本",
}


def _tag_filters() -> list[dict[str, str]]:
    filters: list[dict[str, str]] = []
    for category in CATEGORIES:
        if category["id"] == "0":
            continue
        filters.append(
            {
                "id": category["id"],
                "name": category["name"],
                "query": _TAG_QUERY_ALIASES.get(category["id"], category["name"]),
                "icon": category["icon"],
                "color": category["color"],
            }
        )
    return filters


TAG_FILTERS = _tag_filters()

RANKING_PERIODS = [
    ("日榜", "t"),
    ("周榜", "w"),
    ("月榜", "m"),
    ("总榜", "a"),
]

# Official-ish labels used in status/toasts.
STATUS_TEXT = {
    "queued": "排队中",
    "fetching": "获取章节",
    "downloading": "下载中",
    "packaging": "打包中",
    "completed": "已完成",
    "failed": "失败",
    "cancelled": "已取消",
    "skipped": "已跳过",
}

# Android PrismPic palette (values/colors.xml, light theme)
COLORS = {
    "accent": "#E8843C",
    "accent_dark": "#CC7435",
    "accent_soft": "#FFF3EA",
    "accent_second": "#F0A060",
    "bg": "#FFFAF6",
    "bg_elevated": "#FFFDFB",
    "surface": "#FFFFFF",
    "surface_variant": "#FDF5EF",
    "surface_muted": "#FFF3EA",
    "divider": "#F5EBE4",
    "text_primary": "#3A261D",
    "text_secondary": "#8C6B5A",
    "text_tertiary": "#A28571",
    "text_on_accent": "#FFFFFF",
    "success": "#4F9A73",
    "danger": "#D9534F",
    "warning": "#C98A1E",
    "viewer_bg": "#000000",
}
