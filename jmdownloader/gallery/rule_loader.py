"""Declarative JSON rules and drop-in Python adapters for new gallery sites.

Two extension points are supported (see ``gallery/rules/README.md``):

* ``*.json`` — declarative API rule (no code execution) using a restricted
  JSONPath subset.  It maps a site's JSON response into ``GalleryPost``.
* ``*.py`` — trusted local adapter module exposing ``create_adapter(http,
  settings)`` or an ``ADAPTER`` class.  Use it for sites that need dynamic
  signatures / HTML parsing / multi-step requests.

Both are loaded from the bundled ``gallery/rules`` folder and the writable
``%APPDATA%\\JMComicDownloader\\gallery\\rules`` folder.  User rules are loaded
last and may override a built-in site when ``override`` is true.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import sys
from pathlib import Path
from typing import Any

from ..config import GALLERY_RULES_DIR
from .adapters.base import SiteAdapter, absolute_url, ext_from_url, split_tags, to_int
from .errors import AdapterUnavailable
from .http import HttpClient
from .models import (
    Capabilities,
    GalleryImage,
    GalleryPage,
    GalleryPost,
    PopularOption,
    SearchQuery,
)

log = logging.getLogger(__name__)

_ALLOWED_SCHEMES = ("http://", "https://")


def bundled_rules_dir() -> Path:
    from ..config import resource_path

    if getattr(sys, "frozen", False):
        return resource_path("jmdownloader/gallery/rules")
    return Path(__file__).resolve().parent / "rules"


def user_rules_dir() -> Path:
    """Writable per-user rules directory (``%APPDATA%\\...\\gallery\\rules``)."""
    return Path(GALLERY_RULES_DIR)


def rule_directories(settings=None) -> list[Path]:
    """Directories scanned by the registry, built-in first.

    Both loaders only glob the top level (``*.json`` / ``*.py``); the upstream
    draft importer therefore flattens nested draft files into this directory.
    An optional custom import directory is honoured last so rules imported
    there are reloaded as well.
    """
    candidates = [bundled_rules_dir(), user_rules_dir()]
    if settings is not None:
        custom = str(settings.get("gallery_rules_import_dir", "") or "").strip()
        if custom:
            candidates.append(Path(custom).expanduser())
    directories: list[Path] = []
    seen: set[str] = set()
    for directory in candidates:
        try:
            key = str(directory.resolve())
        except Exception:
            key = str(directory)
        if key in seen:
            continue
        seen.add(key)
        directories.append(directory)
    return directories


def python_adapter_error(text: str) -> str:
    """Shared validation for ``*.py`` adapters (draft import and conversion)."""
    if "create_adapter" not in text and "ADAPTER" not in text:
        return "缺少 create_adapter(http, settings) 或 ADAPTER 定义"
    return ""


# ---------------------------------------------------------------------------
# Restricted JSONPath (only what rules need)
# ---------------------------------------------------------------------------

def _parse_path(path: str) -> list[Any]:
    path = (path or "$").strip()
    if not path.startswith("$"):
        raise ValueError(f"JSONPath 必须以 $ 开头：{path}")
    tokens: list[Any] = []
    index = 1
    length = len(path)
    while index < length:
        char = path[index]
        if char == ".":
            index += 1
            start = index
            while index < length and path[index] not in ".[":
                index += 1
            name = path[start:index]
            if name:
                tokens.append(name)
        elif char == "[":
            end = path.find("]", index)
            if end < 0:
                raise ValueError(f"JSONPath 括号不匹配：{path}")
            inner = path[index + 1 : end].strip()
            if inner == "*":
                tokens.append("*")
            elif inner.startswith("'") and inner.endswith("'"):
                tokens.append(inner[1:-1])
            elif inner.startswith('"') and inner.endswith('"'):
                tokens.append(inner[1:-1])
            else:
                tokens.append(int(inner))
            index = end + 1
        else:
            raise ValueError(f"JSONPath 不支持的字符：{char}")
    return tokens


def select_path(data: Any, path: str) -> list[Any]:
    tokens = _parse_path(path)
    current: list[Any] = [data]
    for token in tokens:
        next_values: list[Any] = []
        for value in current:
            if token == "*":
                if isinstance(value, list):
                    next_values.extend(value)
                elif isinstance(value, dict):
                    next_values.extend(value.values())
            elif isinstance(token, int):
                if isinstance(value, list) and -len(value) <= token < len(value):
                    next_values.append(value[token])
            elif isinstance(value, dict) and token in value:
                next_values.append(value[token])
        current = next_values
        if not current:
            break
    return current


def first_value(data: Any, path: str, default: Any = None) -> Any:
    if not path:
        return default
    try:
        values = select_path(data, path)
    except Exception:
        return default
    return values[0] if values else default


# ---------------------------------------------------------------------------
# Template rendering
# ---------------------------------------------------------------------------

class _Template:
    def __init__(self, query: SearchQuery, page: int, period: str) -> None:
        self.values = {
            "@tags": query.tags.strip(),
            "@page": str(page),
            "@offset": str(max(0, page - 1)),
            "@limit": "100",
            "@period": period,
            "@rating": query.rating,
            "@sort": query.sort,
        }

    def render(self, value: Any) -> Any:
        if isinstance(value, str):
            text = value
            for key, replacement in self.values.items():
                text = text.replace(key, str(replacement))
            return text
        if isinstance(value, list):
            return [self.render(item) for item in value]
        if isinstance(value, dict):
            return {key: self.render(item) for key, item in value.items()}
        return value


# ---------------------------------------------------------------------------
# Declarative adapter
# ---------------------------------------------------------------------------

class RuleAdapter(SiteAdapter):
    def __init__(self, http: HttpClient, settings, rule: dict, source: str = "") -> None:
        site_id = str(rule.get("id") or "").strip()
        if not site_id:
            raise ValueError("规则缺少 id")
        base_url = str(rule.get("base_url") or "").strip().rstrip("/")
        if not base_url.startswith(_ALLOWED_SCHEMES):
            raise ValueError("base_url 必须以 http:// 或 https:// 开头")
        super().__init__(http, settings, site_id=site_id)
        self.name = str(rule.get("name") or site_id)
        self.base_url = base_url
        self.rule = rule
        self.source_path = source
        self.override = bool(rule.get("override", False))
        self._search = rule.get("search") or {}
        self._fields = self._search.get("fields") or {}
        self._page_size = to_int(self._search.get("page_size"))
        self._popular = [item for item in rule.get("popular") or [] if isinstance(item, dict)]
        options: list[PopularOption] = []
        for item in self._popular:
            key = str(item.get("key") or "")
            if not key:
                continue
            periods = tuple(str(period) for period in item.get("periods") or ())
            options.append(
                PopularOption(key, str(item.get("label") or key), periods)
            )
        self.capabilities = Capabilities(
            search=True,
            popular_options=tuple(options),
            rating_filters=("safe", "all"),
            detail=False,
            tag_suggest=False,
        )
        try:
            interval = float(rule.get("rate_limit") or 0)
        except Exception:
            interval = 0.0
        if interval > 0:
            self.http.limiter(self.id).interval = interval

    # -- requests --------------------------------------------------------
    def _request_json(self, request: dict, query: SearchQuery, page: int) -> Any:
        template = _Template(query, page, query.period)
        path = str(request.get("path") or request.get("url") or "/")
        url = absolute_url(self.base_url, path)
        if not url.startswith(_ALLOWED_SCHEMES):
            raise AdapterUnavailable("规则请求地址必须使用 http(s)")
        params = template.render(request.get("query") or {})
        headers = {str(k): str(v) for k, v in (self.rule.get("headers") or {}).items()}
        method = str(request.get("method") or "GET").upper()
        if method != "GET":
            raise AdapterUnavailable("声明式规则目前只支持 GET 请求；需要 POST 请使用 .py 适配器")
        referer = str(self.rule.get("referer") or f"{self.base_url}/")
        return self.http.get_json(
            self.id,
            url,
            params=params or None,
            headers=headers or None,
            referer=referer,
            timeout=(4.0, 15.0),
        )

    def _items(self, data: Any, list_path: str) -> list[dict]:
        values = select_path(data, list_path or "$")
        items: list[dict] = []
        for value in values:
            if isinstance(value, dict):
                items.append(value)
            elif isinstance(value, list):
                items.extend(item for item in value if isinstance(item, dict))
        return items

    def _page(
        self,
        data: Any,
        query: SearchQuery,
        page: int,
        page_size: int,
        list_path: str | None = None,
        total_path: str | None = None,
    ) -> GalleryPage:
        items = self._items(
            data,
            list_path or str(self._search.get("list_path") or "$"),
        )
        posts = [self._post(item) for item in items]
        posts = [post for post in posts if post.id]
        has_more = bool(page_size and len(items) >= page_size)
        total_expression = total_path or str(self._search.get("total_path") or "")
        total = to_int(first_value(data, total_expression)) if total_expression else 0
        return GalleryPage(
            posts=tuple(posts), page=page, has_more=has_more, total=total
        )

    # -- SiteAdapter -----------------------------------------------------
    def search(self, query: SearchQuery) -> GalleryPage:
        if not self._search:
            raise AdapterUnavailable(f"{self.name} 规则缺少 search 配置")
        page = max(1, int(query.page))
        data = self._request_json(
            self._search.get("request") or {}, query, page
        )
        return self._page(data, query, page, self._page_size)

    def popular(self, query: SearchQuery) -> GalleryPage:
        if not self._popular:
            raise AdapterUnavailable(f"{self.name} 规则没有声明榜单")
        key = query.sort or str(self._popular[0].get("key") or "")
        option = next(
            (item for item in self._popular if str(item.get("key")) == key),
            self._popular[0],
        )
        page = max(1, int(query.page))
        request = option.get("request") or self._search.get("request") or {}
        data = self._request_json(request, query, page)
        page_size = to_int(option.get("page_size")) or self._page_size
        return self._page(
            data,
            query,
            page,
            page_size,
            list_path=str(option.get("list_path") or "") or None,
            total_path=str(option.get("total_path") or "") or None,
        )

    # -- parsing ---------------------------------------------------------
    def _field(self, item: dict, name: str, default: Any = "") -> Any:
        expression = self._fields.get(name)
        if not expression:
            return default
        return first_value(item, str(expression), default)

    def _tag_field(self, item: dict) -> list[str]:
        expression = self._fields.get("tags")
        if not expression:
            return []
        try:
            values = select_path(item, str(expression))
        except Exception:
            values = []
        if len(values) == 1 and isinstance(values[0], (list, tuple)):
            return split_tags(values[0])
        if not values:
            return []
        if len(values) == 1:
            text = str(values[0] or "")
            if "," in text and " " not in text.strip():
                return [part.strip() for part in text.split(",") if part.strip()]
            return split_tags(text)
        return split_tags(values)

    def _post(self, item: dict) -> GalleryPost:
        images = self._images(item)
        first_image = images[0] if images else None
        file_url = absolute_url(self.base_url, str(self._field(item, "file", "")))
        if not file_url and first_image is not None:
            file_url = first_image.file_url
        preview = absolute_url(
            self.base_url,
            str(self._field(item, "preview", "") or self._field(item, "sample", "")),
        )
        if not preview and first_image is not None:
            preview = first_image.preview_url
        sample = absolute_url(
            self.base_url, str(self._field(item, "sample", "") or file_url)
        )
        if not sample and first_image is not None:
            sample = first_image.sample_url or first_image.file_url
        ext = str(self._field(item, "ext", "")) or (
            first_image.file_ext if first_image is not None else ""
        ) or ext_from_url(file_url, "jpg")
        page_url = absolute_url(
            self.base_url, str(self._field(item, "page_url", "") or "")
        )
        raw_rating = str(self._field(item, "rating", "s") or "s").lower()
        rating = {
            "general": "s",
            "safe": "s",
            "sensitive": "q",
            "questionable": "q",
            "explicit": "e",
        }.get(raw_rating, raw_rating[:1] or "s")
        return GalleryPost(
            site=self.id,
            id=str(self._field(item, "id", "")),
            preview_url=preview or sample or file_url,
            sample_url=sample,
            file_url=file_url,
            width=to_int(self._field(item, "width", 0)),
            height=to_int(self._field(item, "height", 0)),
            file_ext=ext.lower().lstrip(".") or "jpg",
            tags=tuple(self._tag_field(item)),
            score=to_int(self._field(item, "score", 0)),
            rating=rating,
            page_url=page_url or self.base_url,
            source=str(self._field(item, "source", "") or ""),
            images=tuple(images),
        )

    def _images(self, item: dict) -> list[GalleryImage]:
        expression = ""
        for name in ("images", "media", "media_items"):
            expression = str(self._fields.get(name) or "")
            if expression:
                break
        if not expression:
            return []
        try:
            values = select_path(item, expression)
        except Exception:
            return []
        if len(values) == 1 and isinstance(values[0], (list, tuple)):
            values = list(values[0])
        if isinstance(values, dict):
            values = [values]
        if not isinstance(values, list):
            return []
        result: list[GalleryImage] = []
        seen: set[str] = set()
        for value in values:
            if isinstance(value, str):
                file_url = absolute_url(self.base_url, value)
                preview = file_url
                sample = file_url
                width = 0
                height = 0
                embed_url = ""
                ext = ext_from_url(file_url, "jpg")
                media_type = "video" if ext in ("mp4", "webm", "mov", "m4v") else "image"
            elif isinstance(value, dict):
                def pick(*keys: str) -> str:
                    for key in keys:
                        candidate = value.get(key)
                        if isinstance(candidate, (str, int, float)):
                            text = str(candidate).strip()
                            if text:
                                return text
                    return ""

                file_url = absolute_url(
                    self.base_url,
                    pick("file_url", "file", "url", "src", "video_url", "content"),
                )
                preview = absolute_url(
                    self.base_url,
                    pick("preview_url", "preview", "thumbnail", "thumb", "poster", "image"),
                )
                sample = absolute_url(
                    self.base_url,
                    pick("sample_url", "sample", "large", "medium"),
                )
                if not file_url:
                    file_url = sample or preview
                if not preview:
                    preview = sample or file_url
                if not sample:
                    sample = file_url or preview
                embed_url = absolute_url(
                    self.base_url,
                    pick("embed_url", "embed", "iframe", "video_embed_url"),
                )
                if not file_url:
                    file_url = embed_url
                ext = pick("file_ext", "ext").lower().lstrip(".")
                media_type = pick("media_type", "type", "kind").lower()
                if "/" in media_type:
                    media_type, _, subtype = media_type.partition("/")
                    if not ext:
                        ext = subtype.lower().lstrip(".")
                if not ext:
                    ext = ext_from_url(file_url or preview, "jpg")
                if media_type not in ("image", "video"):
                    media_type = (
                        "video"
                        if ext in ("mp4", "webm", "mov", "m4v")
                        else "image"
                    )
                width = to_int(value.get("width") or value.get("w"))
                height = to_int(value.get("height") or value.get("h"))
            else:
                continue
            if not file_url or file_url in seen:
                continue
            seen.add(file_url)
            result.append(
                GalleryImage(
                    preview_url=preview or file_url,
                    sample_url=sample or file_url,
                    file_url=file_url,
                    width=width,
                    height=height,
                    file_ext=ext,
                    media_type=media_type,
                    embed_url=embed_url,
                )
            )
        return result


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def load_rule_adapters(
    http: HttpClient, settings
) -> tuple[list[SiteAdapter], list[str]]:
    if not bool(settings.get("gallery_rules_enabled", True)):
        return [], []
    adapters: list[SiteAdapter] = []
    errors: list[str] = []
    for directory in rule_directories(settings):
        try:
            if not directory.is_dir():
                continue
            paths = sorted(directory.glob("*.json"))
        except Exception:
            continue
        for path in paths:
            if path.name.startswith("_") or path.name.startswith("."):
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8-sig"))
                if not isinstance(raw, dict):
                    raise ValueError("规则文件必须是 JSON 对象")
                if not bool(raw.get("enabled", True)):
                    continue
                adapters.append(RuleAdapter(http, settings, raw, source=str(path)))
            except Exception as exc:
                message = f"{path.name}: {exc}"
                errors.append(message)
                log.warning("gallery rule failed: %s", message)
    return adapters, errors


def load_python_adapters(
    http: HttpClient, settings
) -> tuple[list[SiteAdapter], list[str]]:
    if not bool(settings.get("gallery_rules_enabled", True)):
        return [], []
    adapters: list[SiteAdapter] = []
    errors: list[str] = []
    for directory in rule_directories(settings):
        try:
            if not directory.is_dir():
                continue
            paths = sorted(directory.glob("*.py"))
        except Exception:
            continue
        for path in paths:
            if path.name.startswith("_") or path.name.startswith("."):
                continue
            try:
                module_name = f"jm_gallery_rule_{path.stem}_{abs(hash(str(path))) % 100000}"
                spec = importlib.util.spec_from_file_location(module_name, path)
                if spec is None or spec.loader is None:
                    raise ValueError("无法加载模块")
                module = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = module
                spec.loader.exec_module(module)
                factory = getattr(module, "create_adapter", None)
                if callable(factory):
                    adapter = factory(http, settings)
                else:
                    adapter = getattr(module, "ADAPTER", None)
                    if isinstance(adapter, type):
                        adapter = adapter(http, settings)
                if adapter is None:
                    raise ValueError("需要 create_adapter(http, settings) 或 ADAPTER 类")
                if not isinstance(adapter, SiteAdapter):
                    raise ValueError("适配器必须继承 SiteAdapter")
                adapter.override = bool(getattr(adapter, "override", False))
                try:
                    adapter.source_path = str(path)
                except Exception:
                    pass
                adapters.append(adapter)
            except Exception as exc:
                message = f"{path.name}: {exc}"
                errors.append(message)
                log.warning("gallery py adapter failed: %s", message)
    return adapters, errors
