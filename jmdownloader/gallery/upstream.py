"""Incremental sync from a GitHub repository (rules/reference source).

Only reads GitHub's public API / raw endpoints through ``HttpClient`` so the
system proxy, route memory and rate limiting are reused.  Changes are shown as
a diff and synced into a **draft** folder under the user rules directory; active
rules and the site enable/disable filter are never overwritten automatically.
"""
from __future__ import annotations

import difflib
import json
import logging
import re
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from string import Template
from urllib.parse import parse_qsl, quote, urljoin, urlsplit

from ..config import GALLERY_RULES_DIR, GALLERY_UPSTREAM_DIR, ensure_dirs
from .errors import GalleryError
from .http import HttpClient

log = logging.getLogger(__name__)

DEFAULT_REPO = "https://github.com/asadahimeka/yandere-masonry"
DEFAULT_BRANCH = "main"
DEFAULT_PATHS = "src/api/"
MAX_FILE_BYTES = 512 * 1024
MAX_FILES = 250


class UpstreamError(GalleryError):
    pass


@dataclass
class UpstreamChange:
    path: str
    status: str  # added / modified / deleted
    sha: str = ""
    old_text: str = ""
    new_text: str = ""

    @property
    def diff(self) -> str:
        label = {"added": "新增", "modified": "修改", "deleted": "删除"}.get(
            self.status, self.status
        )
        old_lines = self.old_text.splitlines(keepends=True)
        new_lines = self.new_text.splitlines(keepends=True)
        body = "".join(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=f"a/{self.path}" if self.old_text else "/dev/null",
                tofile=f"b/{self.path}" if self.new_text else "/dev/null",
                lineterm="\n",
            )
        )
        if not body:
            body = f"{label}：{self.path}\n"
        header = f"### [{label}] {self.path}\n"
        return header + body


@dataclass
class UpstreamReport:
    owner: str
    repo: str
    branch: str
    prefixes: tuple[str, ...]
    changes: list[UpstreamChange] = field(default_factory=list)
    manifest: dict[str, str] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    truncated: bool = False
    checked_at: float = field(default_factory=time.time)

    @property
    def has_changes(self) -> bool:
        return bool(self.changes)

    @property
    def label(self) -> str:
        return f"{self.owner}/{self.repo}@{self.branch}"

    @property
    def full_diff(self) -> str:
        if not self.changes:
            return "上游没有变更。"
        return "\n\n".join(change.diff for change in self.changes)


def parse_repo(value: str) -> tuple[str, str]:
    raw = (value or "").strip()
    if not raw:
        raise UpstreamError("请填写 GitHub 仓库地址")
    if raw.startswith("git@github.com:"):
        raw = raw.split(":", 1)[1]
    if "github.com" in raw:
        parts = [part for part in urlsplit(raw).path.split("/") if part]
        if len(parts) >= 2:
            owner, repo = parts[0], parts[1]
        else:
            raise UpstreamError("GitHub 仓库地址格式不正确")
    else:
        parts = [part for part in raw.split("/") if part]
        if len(parts) >= 2:
            owner, repo = parts[0], parts[1]
        else:
            raise UpstreamError("请填写 owner/repo 或完整 GitHub 地址")
    repo = repo.removesuffix(".git")
    return owner, repo


def parse_prefixes(value: str) -> tuple[str, ...]:
    items: list[str] = []
    for chunk in re.split(r"[,;\s]+", value or ""):
        chunk = chunk.strip().lstrip("/").rstrip("*").rstrip("/")
        if chunk and chunk not in items:
            items.append(chunk)
    return tuple(items)


def _safe_segment(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value or "")
    return cleaned.strip("._") or "default"


@dataclass
class DraftImportReport:
    """Result of copying draft rules into an active rules directory.

    ``imported`` / ``skipped`` / ``failed`` all keep the draft-relative source
    path plus a human-readable reason so the UI can show exactly what happened
    instead of silently importing zero files.
    """

    draft: Path
    target: Path
    imported: list[tuple[str, str]] = field(default_factory=list)
    # (source, target file, site id, mode) for draft source -> generated .py
    generated: list[tuple[str, str, str, str]] = field(default_factory=list)
    # Sites whose generated/existing target was written or already present;
    # used to report blacklist/filter outcomes even when the file was skipped.
    attempted_sites: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    blocked_sites: list[tuple[str, str]] = field(default_factory=list)
    loaded_sites: int = 0
    added_sites: list[str] = field(default_factory=list)
    registry_errors: list[str] = field(default_factory=list)

    @property
    def copied(self) -> int:
        return len(self.imported)

    def summary(self) -> str:
        text = f"已导入 {self.copied}"
        if self.generated:
            text += f"，已生成 {len(self.generated)}"
        text += f"，跳过 {len(self.skipped)}，失败 {len(self.failed)}"
        if self.loaded_sites:
            text += f" · 注册表 {self.loaded_sites} 个站点"
        if self.added_sites:
            text += f" · 新增站点 {', '.join(self.added_sites)}"
        if self.blocked_sites:
            text += f" · 被过滤 {len(self.blocked_sites)}"
        return text

    def details(self) -> str:
        lines = [
            f"草稿目录：{self.draft}",
            f"目标目录：{self.target}",
            f"统计：{self.summary()}",
            "",
        ]
        if self.imported:
            lines.append(f"已导入（{len(self.imported)}）：")
            for source, target in self.imported:
                lines.append(f"  [OK] {source} -> {target}")
            lines.append("")
        if self.generated:
            lines.append(f"已生成规则（{len(self.generated)}）：")
            for source, target, site_id, mode in self.generated:
                lines.append(
                    f"  [GEN] {source} -> {target}"
                    f"（id={site_id}，{mode}，基础功能模式）"
                )
            lines.append("")
        if self.skipped:
            lines.append(f"已跳过（{len(self.skipped)}）：")
            for source, reason in self.skipped:
                lines.append(f"  [SKIP] {source}：{reason}")
            lines.append("")
        if self.failed:
            lines.append(f"失败（{len(self.failed)}）：")
            for source, reason in self.failed:
                lines.append(f"  [FAIL] {source}：{reason}")
            lines.append("")
        if self.added_sites:
            lines.append(f"新增站点：{', '.join(self.added_sites)}")
        if self.blocked_sites:
            lines.append(f"被站点启用规则过滤（{len(self.blocked_sites)}）：")
            for site_id, reason in self.blocked_sites:
                lines.append(f"  [BLOCKED] {site_id}：{reason}")
        if self.registry_errors:
            lines.append(f"规则校验未通过（{len(self.registry_errors)}）：")
            for error in self.registry_errors:
                lines.append(f"  [WARN] {error}")
        if not (self.imported or self.generated or self.skipped or self.failed):
            lines.append("草稿目录中没有可转换/导入的文件。")
        return "\n".join(lines)


def _rule_payload(path: Path) -> tuple[dict | None, str, str]:
    """Validate a JSON rule file; returns (payload, target-stem, error)."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
    except Exception as exc:
        return None, "", f"JSON 解析失败：{exc}"
    if not isinstance(raw, dict):
        return None, "", "规则文件必须是 JSON 对象"
    site_id = str(raw.get("id") or "").strip()
    base_url = str(raw.get("base_url") or "").strip()
    if not site_id:
        return None, "", "缺少 id 字段"
    if not base_url.startswith(("http://", "https://")):
        return None, "", "base_url 必须以 http:// 或 https:// 开头"
    if not isinstance(raw.get("search"), dict) and not raw.get("popular"):
        return None, "", "缺少 search / popular 配置，无法作为站点规则加载"
    return raw, site_id, ""


def _py_payload(path: Path) -> tuple[bytes | None, str]:
    try:
        data = path.read_bytes()
        text = data.decode("utf-8", errors="replace")
    except Exception as exc:
        return None, f"读取失败：{exc}"
    from .rule_loader import python_adapter_error

    error = python_adapter_error(text)
    if error:
        return None, error
    try:
        compile(text, str(path), "exec")
    except SyntaxError as exc:
        return None, f"Python 语法错误：{exc}"
    return data, ""


def _collision_names(relative: Path) -> list[str]:
    """Candidate target names for a draft file, flattened into the root.

    Nested draft files get a stable parent-qualified name first
    (``two/dup.json`` -> ``two__dup.json``) so two same-named files from
    different folders can never overwrite each other.  The bare name is only a
    fallback for rules imported by older builds.
    """
    parts = list(relative.parts[:-1])
    names: list[str] = []
    if parts:
        for depth in range(len(parts), 0, -1):
            names.append("__".join(parts[-depth:]) + "__" + relative.name)
    names.append(relative.name)
    return names


_DRAFT_SOURCE_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
_LOCATION_HOST_RE = re.compile(r"location\.hostname\s*==\s*['\"]([^'\"]+)['\"]")
_URL_HOST_RE = re.compile(r"https?://([A-Za-z0-9.-]+)")
_NEW_URL_RE = re.compile(r"new\s+URL\(\s*['\"]([^'\"]+)['\"]")
_FETCH_LITERAL_RE = re.compile(r"fetch\(\s*[`'\"]([^`'\"]+)[`'\"]")
_PARAM_LINE_RE = re.compile(
    r"searchParams\.set\(\s*['\"]([^'\"]+)['\"]\s*,\s*(.+)"
)
_SELECT_ALL_RE = re.compile(r"querySelectorAll\(\s*['\"]([^'\"]+)['\"]")
_GET_ATTR_RE = re.compile(
    r"getAttribute\(\s*['\"]([^'\"]+)['\"]\s*\)(?P<rest>.{0,140})", re.S
)
_SLICE_RE = re.compile(r"\.slice\(\s*(\d+)")
_TITLE_SPLIT_RE = re.compile(r"\.title\.split\(\s*/(.+?)/")
_RATING_RE = re.compile(r"rating\s*[:=]\s*['\"]([a-zA-Z])['\"]")
_PAGE_LIMIT_RE = re.compile(
    r"(?:pageLimit|perPage|page_size|pageSize|limit)\s*[:=]\s*(\d+)"
)


@dataclass
class DraftSourceAnalysis:
    """Small, site-agnostic extraction result for one draft source file."""

    path: Path
    stem: str
    site_id: str
    name: str
    base_url: str
    mode: str
    request_url: str
    static_params: dict[str, str]
    page_param: str
    page_size: int
    page_value: str
    tags_param: str
    item_selector: str
    link_selector: str
    image_selector: str
    id_attr: str
    id_prefix_len: int
    title_sep: str
    preview_attr: str
    rating: str
    derive_mode: str
    notes: list[str] = field(default_factory=list)
    list_path: str = ""
    field_map: dict[str, str] = field(default_factory=dict)
    basic_only: bool = True
    strict_fallback: bool = True


@dataclass
class ManualRuleOptions:
    """User-editable parameters for a single draft source file."""

    site_id: str = ""
    name: str = ""
    base_url: str = ""
    request_url: str = ""
    mode: str = "html"
    output_format: str = "py"
    page_param: str = "page"
    page_size: int = 40
    page_value: str = "page"
    tags_param: str = "tags"
    static_params: dict[str, str] = field(default_factory=dict)
    item_selector: str = ""
    link_selector: str = "a"
    image_selector: str = "img"
    id_attr: str = "id"
    id_prefix_len: int = 0
    title_sep: str = r"\s+"
    preview_attr: str = "src"
    rating: str = "s"
    derive_mode: str = "simple"
    list_path: str = "$[*]"
    field_map: dict[str, str] = field(default_factory=dict)
    basic_only: bool = True
    strict_fallback: bool = True

    def merge(self, base: "DraftSourceAnalysis") -> "DraftSourceAnalysis":
        mode = self.mode if self.mode in ("html", "json") else base.mode
        page_value = (
            self.page_value
            if self.page_value in ("page", "offset")
            else base.page_value
        )
        if page_value == "offset":
            page_value = f"(page - 1) * {max(1, int(self.page_size))}"
        elif page_value == "page":
            page_value = "page"
        return replace(
            base,
            site_id=_site_id_from_stem(self.site_id or base.stem),
            name=(self.name or base.name).strip() or base.name,
            base_url=(self.base_url or base.base_url).strip().rstrip("/"),
            request_url=(self.request_url or base.request_url).strip(),
            mode=mode,
            static_params=dict(self.static_params or base.static_params),
            page_param=(self.page_param or base.page_param).strip() or "page",
            page_size=max(1, int(self.page_size or base.page_size)),
            page_value=page_value,
            tags_param=(self.tags_param or base.tags_param).strip(),
            item_selector=(self.item_selector or base.item_selector).strip(),
            link_selector=(self.link_selector or base.link_selector).strip() or "a",
            image_selector=(self.image_selector or base.image_selector).strip()
            or "img",
            id_attr=(self.id_attr or base.id_attr).strip() or "id",
            id_prefix_len=max(0, int(self.id_prefix_len or 0)),
            title_sep=(self.title_sep or base.title_sep) or r"\s+",
            preview_attr=(self.preview_attr or base.preview_attr).strip() or "src",
            rating=(
                self.rating
                if self.rating in ("s", "q", "e")
                else base.rating
            ),
            derive_mode=(
                self.derive_mode
                if self.derive_mode in ("thumbnails", "simple")
                else base.derive_mode
            ),
            list_path=(self.list_path or base.list_path or "$[*]").strip(),
            field_map={
                key: value
                for key, value in dict(self.field_map).items()
                if str(value).strip()
            },
            basic_only=bool(self.basic_only),
            strict_fallback=bool(self.strict_fallback),
        )


@dataclass
class DraftFileInfo:
    path: Path
    relative: str
    suffix: str
    size: int
    status: str
    reason: str = ""
    site_id: str = ""
    target: str = ""
    mode: str = ""


@dataclass
class ManualRulePreview:
    path: Path
    site_id: str
    filename: str
    content: str
    output_format: str
    mode: str
    error: str = ""


def _manual_defaults(path: Path) -> ManualRuleOptions:
    """Best-effort defaults for the manual form (never raises)."""
    stem = path.stem
    options = ManualRuleOptions(
        site_id=_site_id_from_stem(stem),
        name=_display_name(stem),
        list_path="$[*]",
        field_map={
            "id": "id",
            "preview": "preview_url",
            "sample": "sample_url",
            "file": "file_url",
            "width": "width",
            "height": "height",
            "tags": "tags",
            "rating": "rating",
            "score": "score",
            "page_url": "page_url",
        },
    )
    try:
        analysis = analyze_draft_source(path)
    except Exception:
        return options
    options.site_id = analysis.site_id
    options.name = analysis.name
    options.base_url = analysis.base_url
    options.request_url = analysis.request_url
    options.mode = analysis.mode
    options.page_param = analysis.page_param
    options.page_size = analysis.page_size
    options.page_value = (
        "offset" if analysis.page_value.startswith("(page - 1)") else "page"
    )
    options.tags_param = analysis.tags_param
    options.static_params = dict(analysis.static_params)
    options.item_selector = analysis.item_selector
    options.link_selector = analysis.link_selector
    options.image_selector = analysis.image_selector
    options.id_attr = analysis.id_attr
    options.id_prefix_len = analysis.id_prefix_len
    options.title_sep = analysis.title_sep
    options.preview_attr = analysis.preview_attr
    options.rating = analysis.rating
    options.derive_mode = analysis.derive_mode
    return options


def _site_id_from_stem(stem: str) -> str:
    value = re.sub(r"[^a-z0-9]+", "-", (stem or "").lower()).strip("-")
    return value or "draft-site"


def _display_name(stem: str) -> str:
    value = re.sub(r"[-_]+", " ", stem or "").strip()
    return value.title() if value else "Draft Site"


def _class_name(site_id: str) -> str:
    parts = [part for part in re.split(r"[-_]+", site_id) if part]
    name = "".join(part[:1].upper() + part[1:] for part in parts) or "Draft"
    if name[0].isdigit():
        name = "Draft" + name
    return name + "DraftAdapter"


def analyze_draft_source(path: Path) -> DraftSourceAnalysis:
    """Extract request/list/field hints from a draft source file.

    The extractor is intentionally heuristic and site-agnostic: it reads the
    first literal request URL, ``searchParams.set`` calls, the first
    ``querySelectorAll`` selector and common id/title/rating hints.  Unmatched
    details remain overridable in the generated adapter.
    """
    text = path.read_text(encoding="utf-8", errors="replace")
    stem = path.stem
    site_id = _site_id_from_stem(stem)
    name = _display_name(stem)

    host = ""
    match = _LOCATION_HOST_RE.search(text)
    if match:
        host = match.group(1).strip()
    if not host:
        match = _URL_HOST_RE.search(text)
        if match:
            host = match.group(1).strip()

    request_url = ""
    match = _NEW_URL_RE.search(text)
    if match:
        request_url = match.group(1).strip()
    if not request_url:
        match = _FETCH_LITERAL_RE.search(text)
        if match:
            request_url = match.group(1).strip()
    if request_url.startswith("//"):
        request_url = "https:" + request_url
    if request_url.startswith("/") and host:
        request_url = f"https://{host}{request_url}"
    if not host:
        match = _URL_HOST_RE.search(request_url)
        if match:
            host = match.group(1).strip()
    base_url = f"https://{host}".rstrip("/") if host else ""
    if not request_url and base_url:
        request_url = base_url + "/"
    if request_url and not request_url.startswith(("http://", "https://")):
        request_url = urljoin(base_url + "/", request_url) if base_url else ""

    static_params: dict[str, str] = {}
    page_param = ""
    page_size = 0
    page_value = "page"
    tags_param = ""
    for match in _PARAM_LINE_RE.finditer(text):
        key = match.group(1).strip()
        raw = match.group(2).strip()
        if raw.endswith(";"):
            raw = raw[:-1].rstrip()
        if raw.endswith(")"):
            raw = raw[:-1].rstrip()
        literal = re.fullmatch(r"['\"](.*?)['\"]", raw, re.S)
        if literal:
            value = literal.group(1)
            if key in ("tags", "tag", "q", "query"):
                tags_param = key
            else:
                static_params[key] = value
            continue
        if key in ("tags", "tag", "q", "query"):
            tags_param = key
            continue
        if key in ("page", "pid", "p", "offset") or "page" in raw.lower():
            page_param = key
            size_match = re.search(r"\*\s*(\d+)", raw)
            if size_match:
                page_size = int(size_match.group(1))
            elif key == "limit":
                static_params.pop("limit", None)
            if "page - 1" in raw or "page-1" in raw or key in ("pid", "offset"):
                page_value = f"(page - 1) * {page_size or 1}"
            else:
                page_value = "page"

    if not page_param:
        page_param = "page"
        page_value = "page"
    if not page_size:
        for key in ("limit", "per_page", "perPage", "page_size", "pageSize"):
            value = str(static_params.get(key, "") or "")
            if value.isdigit():
                page_size = int(value)
                break
    if not page_size:
        limit_match = _PAGE_LIMIT_RE.search(text)
        if limit_match:
            page_size = int(limit_match.group(1))
    if not page_size:
        page_size = 42 if ("booru" in text.lower() or "index.php" in text.lower()) else 40

    if "DOMParser" in text or "querySelector(" in text or "text/html" in text:
        mode = "html"
    elif ".json()" in text or "JSON.parse" in text:
        mode = "json"
    else:
        mode = "html"

    item_selector = ""
    match = _SELECT_ALL_RE.search(text)
    if match:
        item_selector = match.group(1).strip()

    id_attr = "id"
    id_prefix_len = 0
    for match in _GET_ATTR_RE.finditer(text):
        attr = match.group(1).strip()
        if "id" in attr.lower():
            id_attr = attr
            slice_match = _SLICE_RE.search(match.group("rest"))
            if slice_match:
                id_prefix_len = int(slice_match.group(1))
            break

    title_sep = r"\s+"
    match = _TITLE_SPLIT_RE.search(text)
    if match:
        title_sep = match.group(1) or title_sep

    rating = ""
    match = _RATING_RE.search(text)
    if match:
        rating = match.group(1).lower()
    if rating not in ("s", "q", "e"):
        rating = "e" if "nsfw" in text.lower() else "s"

    derive_mode = (
        "thumbnails"
        if "thumbnail_" in text and "thumbnails" in text
        else "simple"
    )
    notes = [
        f"mode={mode}",
        f"request={request_url or '(未识别)'}",
        f"item_selector={item_selector or '(未识别，使用 a[href] 兜底)'}",
        f"page_size={page_size}",
    ]
    if not item_selector:
        notes.append("未识别列表选择器，生成代码使用通用 a[href] + img 兜底")
    if derive_mode == "simple":
        notes.append("未识别缩略图到原图的路径规则，原图默认复用预览地址")

    return DraftSourceAnalysis(
        path=path,
        stem=stem,
        site_id=site_id,
        name=name,
        base_url=base_url,
        mode=mode,
        request_url=request_url,
        static_params=static_params,
        page_param=page_param,
        page_size=max(1, page_size),
        page_value=page_value,
        tags_param=tags_param,
        item_selector=item_selector,
        link_selector="a",
        image_selector="img",
        id_attr=id_attr,
        id_prefix_len=id_prefix_len,
        title_sep=title_sep,
        preview_attr="src",
        rating=rating,
        derive_mode=derive_mode,
        notes=notes,
    )


_HTML_SEARCH_BODY = '''    def search(self, query: SearchQuery) -> GalleryPage:
        page = max(1, int(getattr(query, "page", 1) or 1))
        params = dict(self.static_params)
        params[self.page_param] = str($page_value)
        tags = self.normalize_tags(getattr(query, "tags", "") or "")
        if tags and self.tags_param:
            params[self.tags_param] = tags
        try:
            text = self.http.get_text(
                self.id,
                self.request_url,
                params=params,
                referer=self.referer,
                timeout=(5.0, 20.0),
                retries=2,
            )
        except Exception as exc:
            raise AdapterUnavailable(f"{self.name} 暂时无法访问：{exc}") from exc
        try:
            from bs4 import BeautifulSoup
        except Exception:
            log.debug("HTML parser unavailable", exc_info=True)
            return GalleryPage(posts=(), page=page, has_more=False)
        try:
            soup = BeautifulSoup(text, "html.parser")
        except Exception:
            log.debug("HTML parse failed", exc_info=True)
            return GalleryPage(posts=(), page=page, has_more=False)
        nodes = soup.select(self.item_selector) if self.item_selector else []
        if not nodes:
            nodes = soup.select("a[href]")
        posts = []
        for node in nodes:
            try:
                post = self._parse_item(node)
            except Exception:
                if not self.strict_fallback:
                    raise
                log.debug("skip malformed list item", exc_info=True)
                continue
            if post is not None:
                posts.append(post)
        return GalleryPage(
            posts=tuple(posts),
            page=page,
            has_more=len(posts) >= self.page_size,
        )
'''

_JSON_SEARCH_BODY = '''    def search(self, query: SearchQuery) -> GalleryPage:
        page = max(1, int(getattr(query, "page", 1) or 1))
        params = dict(self.static_params)
        params[self.page_param] = str($page_value)
        tags = self.normalize_tags(getattr(query, "tags", "") or "")
        if tags and self.tags_param:
            params[self.tags_param] = tags
        try:
            data = self.http.get_json(
                self.id,
                self.request_url,
                params=params,
                referer=self.referer,
                timeout=(5.0, 20.0),
                retries=2,
            )
        except Exception as exc:
            raise AdapterUnavailable(f"{self.name} 暂时无法访问：{exc}") from exc
        posts = []
        for item in self._items(data):
            try:
                post = self._parse_item(item)
            except Exception:
                if not self.strict_fallback:
                    raise
                log.debug("skip malformed list item", exc_info=True)
                continue
            if post is not None:
                posts.append(post)
        return GalleryPage(
            posts=tuple(posts),
            page=page,
            has_more=len(posts) >= self.page_size,
        )

    @staticmethod
    def _items(data):
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if isinstance(data, dict):
            for key in ("data", "posts", "results", "items", "images", "rows", "list"):
                value = data.get(key)
                if isinstance(value, list):
                    return [item for item in value if isinstance(item, dict)]
            for value in data.values():
                if (
                    isinstance(value, list)
                    and value
                    and isinstance(value[0], dict)
                ):
                    return [item for item in value if isinstance(item, dict)]
        return []
'''

_HTML_PARSE_METHODS = '''    def _parse_item(self, item):
        if item is None:
            return None
        link = None
        img = None
        try:
            if self.link_selector:
                link = item.select_one(self.link_selector)
            if self.image_selector:
                img = item.select_one(self.image_selector)
        except Exception:
            link = None
            img = None
        if link is None and getattr(item, "name", "") == "a":
            link = item
        if img is None and getattr(item, "name", "") == "img":
            img = item
        if link is None:
            link = item.find("a", href=True)
        if img is None:
            img = item.find("img")
        if img is None:
            return None

        preview = _attr(img, self.preview_attr)
        for name in ("src", "data-src", "data-original", "data-lazy-src"):
            if preview:
                break
            preview = _attr(img, name)
        if not preview:
            return None
        preview = absolute_url(self.base_url, preview)

        raw_id = _attr(link, self.id_attr) if link is not None else ""
        if not raw_id:
            raw_id = _attr(item, self.id_attr)
        site_id = raw_id
        if (
            site_id
            and self.id_prefix_len
            and len(site_id) > self.id_prefix_len
        ):
            site_id = site_id[self.id_prefix_len:]
        if not site_id and link is not None:
            href = _attr(link, "href")
            match = re.search(
                r"(?:id=|/post/|post/show/|/w/|/p/)(\\d+)", href
            )
            if match:
                site_id = match.group(1)
        if not site_id:
            return None

        title = _attr(img, "title") or _attr(img, "alt")
        tags = ()
        if title:
            try:
                parts = re.split(self.title_sep, title)
            except Exception:
                parts = re.split(r"\\s+", title)
            tags = tuple(
                part.strip() for part in parts if part and part.strip()
            )

        file_url = self._derive_file(preview)
        sample_url = self._derive_sample(preview)
        page_url = ""
        if link is not None:
            href = _attr(link, "href")
            if href:
                page_url = absolute_url(self.base_url, href)
        width = to_int(_attr(img, "width"))
        height = to_int(_attr(img, "height"))
        return GalleryPost(
            site=self.id,
            id=str(site_id),
            preview_url=preview,
            sample_url=sample_url or preview,
            file_url=file_url or preview,
            width=width,
            height=height,
            file_ext=self._ext(file_url or preview),
            tags=tags,
            score=0,
            rating=self.default_rating,
            page_url=page_url or self.base_url,
        )

    def _derive_file(self, url):
        if not url:
            return ""
        if self.derive_mode == "thumbnails" and "/thumbnails/" in url:
            url = url.replace("/thumbnails/", "/images/", 1)
            head, _, name = url.rpartition("/")
            if name.startswith("thumbnail_"):
                name = name[len("thumbnail_"):]
            url = f"{head}/{name}" if head else name
            if url.lower().endswith((".jpg", ".jpeg")):
                url = url.rsplit(".", 1)[0] + ".jpeg"
        return url

    def _derive_sample(self, url):
        if not url:
            return ""
        if self.derive_mode == "thumbnails" and "/thumbnails/" in url:
            url = url.replace("/thumbnails/", "/samples/", 1)
            head, _, name = url.rpartition("/")
            if name.startswith("thumbnail_"):
                name = "sample_" + name[len("thumbnail_"):]
            url = f"{head}/{name}" if head else name
        return url

    @staticmethod
    def _ext(url):
        match = re.search(r"\\.([A-Za-z0-9]{2,5})(?:[?#]|\\Z)", url or "")
        ext = match.group(1).lower() if match else "jpg"
        return "jpg" if ext == "jpeg" else ext
'''

_JSON_PARSE_METHODS = '''    def _parse_item(self, item):
        if not isinstance(item, dict):
            return None
        site_id = _first(item, "id", "post_id", "postId", "image_id", "imageId", "pid")
        if not site_id:
            return None
        preview = absolute_url(
            self.base_url,
            str(
                _first(
                    item,
                    "preview_url", "previewUrl", "thumb", "thumbnail",
                    "thumb_url", "thumbUrl", "sample_url", "sampleUrl", "url",
                )
            ),
        )
        sample = absolute_url(
            self.base_url,
            str(
                _first(
                    item,
                    "sample_url", "sampleUrl", "large_file_url", "largeFileUrl",
                )
            ),
        )
        file_url = absolute_url(
            self.base_url,
            str(
                _first(
                    item,
                    "file_url", "fileUrl", "file", "src", "download_url",
                    "downloadUrl", "url", "image", "original", "path",
                )
            ),
        )
        if not preview:
            preview = sample or file_url
        if not file_url:
            file_url = sample or preview
        if not preview and not file_url:
            return None
        tags = tuple(
            split_tags(
                _first(item, "tags", "tag_string", "tagString", "tag_list")
            )
        )
        rating_raw = str(
            _first(item, "rating", "rating_name", "ratingName") or "s"
        ).lower()
        rating = {
            "general": "s",
            "safe": "s",
            "sensitive": "q",
            "questionable": "q",
            "explicit": "e",
        }.get(rating_raw, rating_raw[:1] or "s")
        width = to_int(
            _first(item, "width", "image_width", "imageWidth", "dimension_x")
        )
        height = to_int(
            _first(item, "height", "image_height", "imageHeight", "dimension_y")
        )
        page_url = absolute_url(
            self.base_url,
            str(
                _first(
                    item,
                    "page_url", "pageUrl", "post_url", "postUrl",
                    "postView", "post_view",
                )
            ),
        )
        return GalleryPost(
            site=self.id,
            id=str(site_id),
            preview_url=preview or file_url,
            sample_url=sample or file_url or preview,
            file_url=file_url or preview,
            width=width,
            height=height,
            file_ext=self._ext(file_url or preview),
            tags=tags,
            score=to_int(_first(item, "score", "total_score", "totalScore")),
            rating=rating,
            page_url=page_url or self.base_url,
        )

    @staticmethod
    def _ext(url):
        match = re.search(r"\\.([A-Za-z0-9]{2,5})(?:[?#]|\\Z)", url or "")
        ext = match.group(1).lower() if match else "jpg"
        return "jpg" if ext == "jpeg" else ext
'''

_JSON_PARSE_METHODS = '''    def _items(self, data):
        path = (self.list_path or "").strip()
        if path and path not in ("$", "$[*]"):
            current = data
            raw = path.replace("$.", "").replace("[*]", ".*")
            for token in raw.split("."):
                token = token.strip()
                if not token:
                    continue
                if token == "*":
                    if isinstance(current, dict):
                        current = list(current.values())
                    elif not isinstance(current, list):
                        return []
                elif isinstance(current, dict):
                    current = current.get(token)
                elif isinstance(current, list) and token.isdigit():
                    try:
                        current = current[int(token)]
                    except Exception:
                        return []
                else:
                    return []
            data = current
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if isinstance(data, dict):
            for key in ("data", "posts", "results", "items", "images", "rows", "list"):
                value = data.get(key)
                if isinstance(value, list):
                    return [item for item in value if isinstance(item, dict)]
            for value in data.values():
                if (
                    isinstance(value, list)
                    and value
                    and isinstance(value[0], dict)
                ):
                    return [item for item in value if isinstance(item, dict)]
        return []

    def _field(self, item, name):
        key = str(self.field_map.get(name, "") or "").strip()
        if key.startswith("$."):
            key = key[2:]
        fallbacks = {
            "id": ("id", "post_id", "postId", "image_id", "imageId", "pid"),
            "preview": (
                "preview_url", "previewUrl", "thumb", "thumbnail",
                "thumb_url", "thumbUrl", "sample_url", "sampleUrl", "url",
            ),
            "sample": (
                "sample_url", "sampleUrl", "large_file_url", "largeFileUrl",
            ),
            "file": (
                "file_url", "fileUrl", "file", "src", "download_url",
                "downloadUrl", "url", "image", "original", "path",
            ),
            "width": ("width", "image_width", "imageWidth", "dimension_x"),
            "height": ("height", "image_height", "imageHeight", "dimension_y"),
            "tags": ("tags", "tag_string", "tagString", "tag_list"),
            "rating": ("rating", "rating_name", "ratingName"),
            "score": ("score", "total_score", "totalScore"),
            "page_url": (
                "page_url", "pageUrl", "post_url", "postUrl",
                "postView", "post_view",
            ),
            "ext": ("file_ext", "fileExt", "ext", "extension"),
        }.get(name, ())
        keys = ([key] if key else []) + list(fallbacks)
        return _first(item, *keys)

    def _parse_item(self, item):
        if not isinstance(item, dict):
            return None
        site_id = self._field(item, "id")
        if not site_id:
            return None
        preview = absolute_url(self.base_url, str(self._field(item, "preview")))
        sample = absolute_url(self.base_url, str(self._field(item, "sample")))
        file_url = absolute_url(self.base_url, str(self._field(item, "file")))
        if not preview:
            preview = sample or file_url
        if not file_url:
            file_url = sample or preview
        if not preview and not file_url:
            return None
        tags = tuple(split_tags(self._field(item, "tags")))
        rating_raw = str(self._field(item, "rating") or "s").lower()
        rating = {
            "general": "s",
            "safe": "s",
            "sensitive": "q",
            "questionable": "q",
            "explicit": "e",
        }.get(rating_raw, rating_raw[:1] or "s")
        width = to_int(self._field(item, "width"))
        height = to_int(self._field(item, "height"))
        page_url = absolute_url(self.base_url, str(self._field(item, "page_url")))
        ext = str(self._field(item, "ext") or "").lower().lstrip(".")
        if ext not in ("jpg", "jpeg", "png", "gif", "webp", "bmp", "avif", "mp4", "webm", "mov", "m4v"):
            ext = ""
        return GalleryPost(
            site=self.id,
            id=str(site_id),
            preview_url=preview or file_url,
            sample_url=sample or file_url or preview,
            file_url=file_url or preview,
            width=width,
            height=height,
            file_ext=ext or self._ext(file_url or preview),
            tags=tags,
            score=to_int(self._field(item, "score")),
            rating=rating,
            page_url=page_url or self.base_url,
        )

    @staticmethod
    def _ext(url):
        match = re.search(r"\\.([A-Za-z0-9]{2,5})(?:[?#]|\\Z)", url or "")
        ext = match.group(1).lower() if match else "jpg"
        return "jpg" if ext == "jpeg" else ext
'''

_ADAPTER_TEMPLATE = Template('''# -*- coding: utf-8 -*-
# Generated by the gallery draft converter ($mode).
# Source: $source_label
# Detected: mode=$mode, request=$header_request
# List selector: $header_selector
#
# Basic mode enables search/list + preview/sample/original URLs only.
# Ranking, detail and tag-suggestion APIs are intentionally left disabled so a
# missing/unsupported endpoint cannot break normal browsing.
#
# Extend here when needed:
#   - search(): request path, query parameters, paging
#   - _parse_item(): field mapping, tags, rating, original URL rules
#   - popular() / detail(): implement only when the site actually supports them
"""Auto-generated SiteAdapter converted from a draft source file."""
from __future__ import annotations

import logging
import re

from jmdownloader.gallery.adapters.base import (
    SiteAdapter,
    absolute_url,
    split_tags,
    to_int,
)
from jmdownloader.gallery.errors import AdapterUnavailable
from jmdownloader.gallery.models import (
    Capabilities,
    GalleryPage,
    GalleryPost,
    SearchQuery,
)

log = logging.getLogger(__name__)


def _attr(element, name):
    if element is None or not name:
        return ""
    try:
        value = element.get(name)
    except Exception:
        return ""
    return str(value or "").strip()


def _first(mapping, *keys):
    if not isinstance(mapping, dict):
        return ""
    for key in keys:
        try:
            value = mapping.get(key)
        except Exception:
            continue
        if value is not None and value != "":
            return value
    return ""


class $class_name(SiteAdapter):
    id = $site_id
    name = $name
    base_url = $base_url
    override = False
    page_size = $page_size
    capabilities = Capabilities(
        search=True,
        popular_options=(),
        rating_filters=("safe", "all"),
        detail=$detail_flag,
        tag_suggest=$tag_suggest_flag,
    )
    static_params = $static_params
    page_param = $page_param
    tags_param = $tags_param
    request_url = $request_url
    item_selector = $item_selector
    link_selector = $link_selector
    image_selector = $image_selector
    id_attr = $id_attr
    id_prefix_len = $id_prefix_len
    title_sep = $title_sep
    preview_attr = $preview_attr
    default_rating = $default_rating
    derive_mode = $derive_mode
    list_path = $list_path
    field_map = $field_map
    basic_only = $basic_only
    strict_fallback = $strict_fallback

    def __init__(self, http, settings=None):
        super().__init__(http, settings, site_id=self.id)

$search_body

$parse_methods


def create_adapter(http, settings):
    return $class_name(http, settings)
''')


def render_draft_adapter(
    analysis: DraftSourceAnalysis,
    site_id: str,
    *,
    basic_only: bool = True,
) -> str:
    """Render a safe, loadable Python adapter for a draft source file."""
    search_body = (
        _HTML_SEARCH_BODY if analysis.mode == "html" else _JSON_SEARCH_BODY
    )
    parse_methods = (
        _HTML_PARSE_METHODS if analysis.mode == "html" else _JSON_PARSE_METHODS
    )
    search_body = search_body.replace("$page_value", analysis.page_value)
    header_mode = analysis.mode + ("/basic" if basic_only else "")
    basic = bool(basic_only)
    return _ADAPTER_TEMPLATE.substitute(
        source_label=analysis.path.name,
        mode=header_mode,
        header_request=analysis.request_url or "(unresolved)",
        header_selector=(
            analysis.item_selector
            or analysis.list_path
            or "(fallback a[href] / auto list)"
        ),
        class_name=_class_name(site_id),
        site_id=repr(site_id),
        name=repr(analysis.name),
        base_url=repr(analysis.base_url),
        page_size=int(analysis.page_size),
        static_params=repr(dict(analysis.static_params)),
        page_param=repr(analysis.page_param),
        tags_param=repr(analysis.tags_param),
        request_url=repr(analysis.request_url),
        item_selector=repr(analysis.item_selector),
        link_selector=repr(analysis.link_selector),
        image_selector=repr(analysis.image_selector),
        id_attr=repr(analysis.id_attr),
        id_prefix_len=int(analysis.id_prefix_len),
        title_sep=repr(analysis.title_sep),
        preview_attr=repr(analysis.preview_attr),
        default_rating=repr(analysis.rating),
        derive_mode=repr(analysis.derive_mode),
        list_path=repr(analysis.list_path or ""),
        field_map=repr(dict(analysis.field_map)),
        basic_only=repr(basic),
        strict_fallback=repr(bool(analysis.strict_fallback)),
        detail_flag="False" if basic else "True",
        tag_suggest_flag="False" if basic else "True",
        search_body=search_body,
        parse_methods=parse_methods,
    )


def _read_adapter_id(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""
    match = re.search(r"^\s*id\s*=\s*['\"]([^'\"]+)['\"]", text, re.M)
    return match.group(1).strip() if match else ""


def _json_rule_payload(
    analysis: DraftSourceAnalysis, site_id: str
) -> dict:
    if analysis.mode != "json":
        raise ValueError("HTML 列表无法用声明式 JSON 解析，请改用 .py 适配器")
    if (
        analysis.page_value.startswith("(page - 1)")
        and max(1, int(analysis.page_size)) != 1
    ):
        raise ValueError(
            "声明式 JSON 无法表达“(页码 - 1) × 每页条数”的偏移，"
            "请改用 .py 适配器"
        )
    if not analysis.base_url.startswith(("http://", "https://")):
        raise ValueError("基础地址必须以 http:// 或 https:// 开头")
    parts = urlsplit(analysis.request_url)
    path = parts.path or "/"
    query: dict[str, str] = {}
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        query[key] = value
    query.update(
        {
            str(key): str(value)
            for key, value in analysis.static_params.items()
            if str(key)
        }
    )
    query[analysis.page_param or "page"] = (
        "@offset"
        if analysis.page_value.startswith("(page - 1)")
        else "@page"
    )
    if analysis.tags_param:
        query[analysis.tags_param] = "@tags"
    fields: dict[str, str] = {}
    for name, key in analysis.field_map.items():
        key = str(key or "").strip()
        if not key:
            continue
        fields[str(name)] = key if key.startswith("$") else f"$.{key}"
    return {
        "schema": 1,
        "id": site_id,
        "name": analysis.name,
        "enabled": True,
        "override": False,
        "base_url": analysis.base_url,
        "referer": analysis.base_url.rstrip("/") + "/",
        "rate_limit": 0.6,
        "headers": {},
        "search": {
            "request": {
                "method": "GET",
                "path": path,
                "query": query,
            },
            "list_path": analysis.list_path or "$[*]",
            "page_size": max(1, int(analysis.page_size)),
            "fields": fields,
        },
    }


class UpstreamService:
    def __init__(self, service) -> None:
        self.service = service
        self.settings = service.settings
        self.http: HttpClient = service.http

    # -- configuration ---------------------------------------------------
    def config(self) -> dict:
        repo = str(
            self.settings.get("gallery_upstream_repo", DEFAULT_REPO) or DEFAULT_REPO
        )
        branch = str(
            self.settings.get("gallery_upstream_branch", DEFAULT_BRANCH)
            or DEFAULT_BRANCH
        ).strip()
        prefixes = parse_prefixes(
            str(
                self.settings.get("gallery_upstream_paths", DEFAULT_PATHS)
                or DEFAULT_PATHS
            )
        )
        owner, name = parse_repo(repo)
        if not branch:
            raise UpstreamError("请填写分支")
        return {
            "repo": f"{owner}/{name}",
            "owner": owner,
            "name": name,
            "branch": branch,
            "prefixes": prefixes,
            "token": str(self.settings.get("gallery_upstream_token", "") or "").strip(),
        }

    def draft_dir(self) -> Path:
        cfg = self.config()
        return (
            GALLERY_RULES_DIR
            / "upstream_draft"
            / f"{cfg['owner']}_{cfg['name']}"
            / _safe_segment(cfg["branch"])
        )

    def baseline_dir(self) -> Path:
        cfg = self.config()
        return (
            GALLERY_UPSTREAM_DIR
            / f"{cfg['owner']}_{cfg['name']}"
            / _safe_segment(cfg["branch"])
        )

    # -- GitHub requests -------------------------------------------------
    def _headers(self, cfg: dict) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if cfg.get("token"):
            headers["Authorization"] = f"Bearer {cfg['token']}"
        return headers

    def _tree(self, cfg: dict) -> tuple[list[dict], bool]:
        branch = quote(cfg["branch"], safe="")
        url = (
            f"https://api.github.com/repos/{cfg['owner']}/{cfg['name']}"
            f"/git/trees/{branch}?recursive=1"
        )
        data = self.http.get_json(
            "github",
            url,
            headers=self._headers(cfg),
            referer=f"https://github.com/{cfg['owner']}/{cfg['name']}",
            timeout=(5.0, 25.0),
            retries=2,
        )
        if not isinstance(data, dict):
            raise UpstreamError("GitHub 返回了异常数据")
        if data.get("message") and not data.get("tree"):
            raise UpstreamError(f"GitHub：{data.get('message')}")
        tree = data.get("tree") or []
        return [item for item in tree if isinstance(item, dict)], bool(
            data.get("truncated")
        )

    def _raw(self, cfg: dict, path: str) -> str:
        branch = quote(cfg["branch"], safe="")
        url = (
            f"https://raw.githubusercontent.com/{cfg['owner']}/{cfg['name']}"
            f"/{branch}/{quote(path, safe='/')}"
        )
        return self.http.get_text(
            "github",
            url,
            headers={"Accept": "text/plain"},
            referer=f"https://github.com/{cfg['owner']}/{cfg['name']}",
            timeout=(5.0, 25.0),
            retries=2,
        )

    # -- local baseline --------------------------------------------------
    def _manifest_path(self) -> Path:
        return self.baseline_dir() / "manifest.json"

    def _load_manifest(self) -> dict[str, str]:
        try:
            data = json.loads(self._manifest_path().read_text(encoding="utf-8"))
        except Exception:
            return {}
        files = data.get("files") if isinstance(data, dict) else None
        if not isinstance(files, dict):
            return {}
        return {str(key): str(value) for key, value in files.items()}

    def _read_baseline(self, path: str) -> str:
        try:
            return (self.baseline_dir() / path).read_text(
                encoding="utf-8", errors="replace"
            )
        except Exception:
            return ""

    @staticmethod
    def _matches(path: str, prefixes: tuple[str, ...]) -> bool:
        if not prefixes:
            return True
        for prefix in prefixes:
            if path == prefix or path.startswith(prefix + "/"):
                return True
        return False

    # -- check -----------------------------------------------------------
    def check(self) -> UpstreamReport:
        cfg = self.config()
        self.baseline_dir().mkdir(parents=True, exist_ok=True)
        tree, truncated = self._tree(cfg)
        manifest = self._load_manifest()
        current: dict[str, str] = {}
        for item in tree:
            if item.get("type") != "blob":
                continue
            path = str(item.get("path") or "")
            sha = str(item.get("sha") or "")
            if not path or not sha or not self._matches(path, cfg["prefixes"]):
                continue
            current[path] = sha

        report = UpstreamReport(
            owner=cfg["owner"],
            repo=cfg["name"],
            branch=cfg["branch"],
            prefixes=cfg["prefixes"],
            manifest={
                path: sha
                for path, sha in current.items()
                if manifest.get(path) == sha
            },
            truncated=truncated,
        )
        changed_paths = [
            path for path, sha in current.items() if manifest.get(path) != sha
        ]
        changed_paths.sort()
        if len(changed_paths) > MAX_FILES:
            raise UpstreamError(
                f"本次变更 {len(changed_paths)} 个文件，超过 {MAX_FILES} 个；"
                "请缩小同步路径前缀后再试"
            )
        for path in changed_paths:
            sha = current.get(path, "")
            old_text = self._read_baseline(path)
            try:
                new_text = self._raw(cfg, path)
            except Exception as exc:
                report.errors.append(f"{path}: {exc}")
                continue
            if "\x00" in new_text[:4096]:
                report.errors.append(f"{path}: 二进制文件已跳过")
                continue
            status = "modified" if old_text else "added"
            report.changes.append(
                UpstreamChange(
                    path=path,
                    status=status,
                    sha=sha,
                    old_text=old_text,
                    new_text=new_text,
                )
            )
            report.manifest[path] = sha

        for path in sorted(manifest.keys()):
            if not self._matches(path, cfg["prefixes"]):
                continue
            if path in current:
                continue
            report.changes.append(
                UpstreamChange(
                    path=path,
                    status="deleted",
                    old_text=self._read_baseline(path),
                    new_text="",
                )
            )
        return report

    # -- sync ------------------------------------------------------------
    def sync(self, report: UpstreamReport) -> tuple[int, Path]:
        draft_root = self.draft_dir()
        baseline_root = self.baseline_dir()
        written = 0
        for change in report.changes:
            target = draft_root / change.path
            baseline = baseline_root / change.path
            if change.status == "deleted":
                for path in (target, baseline):
                    try:
                        if path.exists():
                            path.unlink()
                    except Exception:
                        pass
                continue
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(change.new_text, encoding="utf-8", newline="")
                baseline.parent.mkdir(parents=True, exist_ok=True)
                baseline.write_text(change.new_text, encoding="utf-8", newline="")
                written += 1
            except Exception as exc:
                log.warning("upstream sync failed for %s: %s", change.path, exc)
                report.errors.append(f"{change.path}: {exc}")
        ensure_dirs()
        manifest = {
            "repo": f"{report.owner}/{report.repo}",
            "branch": report.branch,
            "prefixes": list(report.prefixes),
            "checked_at": int(report.checked_at),
            "files": report.manifest,
        }
        try:
            baseline_root.mkdir(parents=True, exist_ok=True)
            self._manifest_path().write_text(
                json.dumps(manifest, ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
        except Exception:
            log.debug("upstream manifest save failed", exc_info=True)
        try:
            draft_root.mkdir(parents=True, exist_ok=True)
            (draft_root / "README.txt").write_text(
                "This folder contains files synced from "
                f"{report.owner}/{report.repo}@{report.branch}.\n"
                "It is a draft only; the gallery never loads rules recursively.\n"
                "Use the gallery settings '导入草稿规则' action to copy *.json/*.py\n"
                "into the active rules directory (existing files are not overwritten).\n",
                encoding="utf-8",
            )
        except Exception:
            pass
        return written, draft_root

    # -- draft import ----------------------------------------------------
    def rule_target_dir(self) -> Path:
        """Resolve the active rules directory configured in the settings."""
        try:
            return self.service.registry.resolve_rule_target()
        except AttributeError:
            return Path(GALLERY_RULES_DIR)

    def import_draft(
        self, target: Path | None = None, *, overwrite: bool = False
    ) -> DraftImportReport:
        """Copy ``*.json`` / ``*.py`` from the draft into an active rules dir.

        Historically this only copied top-level files and silently ignored
        unsupported upstream sources, so importing a TypeScript-based upstream
        reported success while adding nothing.  Now every file is classified
        (imported / skipped / failed with a reason), collisions are resolved
        without overwriting active rules, and the report can be shown verbatim.
        """
        draft = self.draft_dir()
        rules_root = Path(target) if target is not None else self.rule_target_dir()
        report = DraftImportReport(draft=draft, target=rules_root)
        if not draft.is_dir():
            report.failed.append((str(draft), "草稿目录不存在，请先同步到草稿"))
            log.warning("draft import: draft directory missing: %s", draft)
            return report
        try:
            rules_root.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            report.failed.append((str(rules_root), f"无法创建目标目录：{exc}"))
            return report

        reserved: set[str] = set()
        for path in sorted(draft.rglob("*")):
            if not path.is_file():
                continue
            try:
                relative = path.relative_to(draft)
            except ValueError:  # pragma: no cover - defensive
                relative = Path(path.name)
            if any(part.startswith(".") for part in relative.parts):
                continue
            suffix = path.suffix.lower()
            source = relative.as_posix()
            if suffix == ".json":
                payload, _site_id, error = _rule_payload(path)
                if error:
                    report.failed.append((source, error))
                    continue
                data = (
                    json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
                ).encode("utf-8")
            elif suffix == ".py":
                data, error = _py_payload(path)
                if error:
                    report.failed.append((source, error))
                    continue
            else:
                reason = (
                    "非规则文件（仅导入 .json / .py）"
                    if suffix not in (".txt", ".md")
                    else f"说明文件（{suffix}），无需导入"
                )
                report.skipped.append((source, reason))
                continue

            target_name = self._write_rule_file(
                rules_root, relative, data, reserved, overwrite
            )
            if isinstance(target_name, tuple):
                state, reason = target_name
                if state in ("same", "exists"):
                    report.skipped.append((source, reason))
                else:
                    report.failed.append((source, reason))
                continue
            reserved.add(target_name)
            report.imported.append((source, target_name))
            log.info("draft import: %s -> %s", source, rules_root / target_name)

        log.info(
            "draft import summary: imported=%d skipped=%d failed=%d target=%s",
            report.copied,
            len(report.skipped),
            len(report.failed),
            rules_root,
        )
        if report.failed:
            for source, reason in report.failed:
                log.warning("draft import failed: %s: %s", source, reason)
        if report.skipped:
            log.info("draft import skipped: %s", report.skipped)
        return report

    @staticmethod
    def _write_rule_file(
        rules_root: Path,
        relative: Path,
        data: bytes,
        reserved: set[str],
        overwrite: bool,
    ) -> str | tuple[str, str]:
        """Write ``data`` under a collision-free name in ``rules_root``.

        Returns the written file name, or ``("same"|"failed", reason)``.
        """
        chosen: str | None = None
        for candidate in _collision_names(relative):
            if candidate in reserved:
                continue
            target = rules_root / candidate
            if target.exists():
                try:
                    if target.read_bytes() == data:
                        return ("same", f"目标已存在且内容相同：{candidate}")
                except Exception:
                    pass
                if overwrite:
                    chosen = candidate
                    break
                # Same base name from another draft sub-folder: try the
                # parent-qualified alternative before reporting a skip.
                continue
            chosen = candidate
            break
        if chosen is None:
            return ("exists", "同名文件已存在（开启覆盖后才会写入）")

        target = rules_root / chosen
        temporary = target.with_name(f"{target.name}.part")
        try:
            temporary.write_bytes(data)
            temporary.replace(target)
        except Exception as exc:
            try:
                temporary.unlink(missing_ok=True)
            except Exception:
                pass
            return ("failed", f"写入失败：{exc}")
        return chosen

    def import_and_reload(
        self, target: Path | None = None, *, overwrite: bool = False
    ) -> DraftImportReport:
        """Import, rebuild the registry and compute which sites became visible."""
        before = set(self.service.registry.ids())
        report = self.import_draft(target, overwrite=overwrite)
        try:
            loaded, errors = self.service.registry.reload()
        except Exception as exc:  # pragma: no cover - defensive
            report.failed.append(("registry", f"重载注册表失败：{exc}"))
            return report
        after = set(self.service.registry.ids())
        report.loaded_sites = int(loaded)
        report.registry_errors = list(errors)
        report.added_sites = sorted(after - before)
        log.info(
            "draft import reload: registry=%d added=%s errors=%d",
            loaded,
            report.added_sites,
            len(errors),
        )
        return report

    def convert_draft_files(
        self,
        paths,
        target: Path | None = None,
        *,
        overwrite: bool = False,
        basic_only: bool | None = None,
    ) -> DraftImportReport:
        """Convert selected draft files into active rules.

        ``*.py`` / ``*.json`` are validated and copied unchanged (JSON gets a
        normalized pretty-print).  ``*.ts``/``*.js`` family files are analysed
        and rendered into a **basic-mode** Python adapter.  Only the files the
        caller explicitly selects are converted, never a whole draft folder.
        """
        draft = self.draft_dir()
        rules_root = Path(target) if target is not None else self.rule_target_dir()
        report = DraftImportReport(draft=draft, target=rules_root)
        if basic_only is None:
            basic_only = bool(
                self.settings.get("gallery_rules_convert_basic", True)
            )
        selected = [Path(item) for item in (paths or [])]
        if not selected:
            report.failed.append(("(selection)", "未选择任何草稿文件"))
            return report
        if not draft.is_dir():
            report.failed.append((str(draft), "草稿目录不存在，请先同步到草稿"))
            return report
        try:
            rules_root.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            report.failed.append((str(rules_root), f"无法创建目标目录：{exc}"))
            return report

        draft_root = draft.resolve()
        reserved: set[str] = set()
        for path in selected:
            try:
                resolved = path.resolve()
                relative = resolved.relative_to(draft_root)
            except Exception:
                report.failed.append((str(path), "文件不在草稿目录内"))
                continue
            if not resolved.is_file():
                report.failed.append((str(path), "文件不存在"))
                continue
            source = relative.as_posix()
            suffix = resolved.suffix.lower()

            if suffix == ".py":
                data, error = _py_payload(resolved)
                if error:
                    report.failed.append((source, error))
                    continue
                result = self._write_rule_file(
                    rules_root,
                    relative,
                    data,
                    reserved,
                    overwrite,
                )
                if self._record_written(
                    report, source, result, reserved, "adapter"
                ) or (isinstance(result, tuple) and result[0] in ("same", "exists")):
                    adapter_id = _read_adapter_id(resolved)
                    if adapter_id:
                        report.attempted_sites.append(adapter_id)
                continue

            if suffix == ".json":
                payload, site_id, error = _rule_payload(resolved)
                if error:
                    report.failed.append((source, error))
                    continue
                data = (
                    json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
                ).encode("utf-8")
                result = self._write_rule_file(
                    rules_root,
                    relative,
                    data,
                    reserved,
                    overwrite,
                )
                if self._record_written(
                    report, source, result, reserved, "rule"
                ) or (isinstance(result, tuple) and result[0] in ("same", "exists")):
                    report.attempted_sites.append(site_id)
                continue

            if suffix not in _DRAFT_SOURCE_SUFFIXES:
                report.failed.append(
                    (
                        source,
                        f"不支持转换的文件类型：{suffix or '无扩展名'}"
                        "（支持 .py/.json/.ts/.tsx/.js/.jsx/.mjs/.cjs）",
                    )
                )
                continue

            try:
                analysis = analyze_draft_source(resolved)
            except Exception as exc:
                report.failed.append((source, f"源码分析失败：{exc}"))
                continue
            if not analysis.base_url or not analysis.request_url:
                report.failed.append(
                    (
                        source,
                        "未能识别站点域名或请求地址；请手动补充 .py 适配器",
                    )
                )
                continue

            site_id = analysis.site_id
            existing = rules_root / f"{site_id}.py"
            existing_id = _read_adapter_id(existing) if existing.exists() else ""
            target_rel = Path(existing.name) if existing_id else Path(f"{site_id}.py")
            if existing_id:
                site_id = existing_id
            else:
                occupied = set(self.service.registry.ids())
                try:
                    occupied.update(self.service.registry.builtin_ids())
                except Exception:
                    pass
                if site_id in occupied:
                    # Do not silently override an existing/enabled site id.
                    site_id = f"upstream-{site_id}"
            try:
                code = render_draft_adapter(
                    analysis, site_id, basic_only=basic_only
                )
                compile(code, f"<generated {site_id}>", "exec")
            except Exception as exc:
                report.failed.append((source, f"生成 .py 代码失败：{exc}"))
                continue
            result = self._write_rule_file(
                rules_root,
                target_rel,
                code.encode("utf-8"),
                reserved,
                overwrite,
            )
            if isinstance(result, tuple):
                if result[0] in ("same", "exists"):
                    report.attempted_sites.append(site_id)
            else:
                report.attempted_sites.append(site_id)
            if self._record_written(report, source, result, reserved, "generated"):
                report.generated.append(
                    (source, result, site_id, analysis.mode)
                )
                log.info(
                    "draft convert: %s -> %s (%s, basic=%s)",
                    source,
                    result,
                    analysis.mode,
                    bool(basic_only),
                )

        self._reload_after_write(report)
        log.info(
            "draft convert summary: generated=%d imported=%d skipped=%d "
            "failed=%d target=%s",
            len(report.generated),
            report.copied,
            len(report.skipped),
            len(report.failed),
            rules_root,
        )
        return report

    @staticmethod
    def _record_written(
        report: DraftImportReport,
        source: str,
        result,
        reserved: set[str],
        kind: str,
    ) -> bool:
        if isinstance(result, tuple):
            state, reason = result
            if state in ("same", "exists"):
                report.skipped.append((source, reason))
            else:
                report.failed.append((source, reason))
            return False
        reserved.add(result)
        if kind in ("adapter", "rule"):
            report.imported.append((source, result))
        return True

    def _reload_after_write(self, report: DraftImportReport) -> None:
        registry = self.service.registry
        before = set(registry.ids())
        try:
            loaded, errors = registry.reload()
        except Exception as exc:  # pragma: no cover - defensive
            report.failed.append(("registry", f"重载注册表失败：{exc}"))
            return
        after = set(registry.ids())
        report.loaded_sites = int(loaded)
        report.registry_errors = list(errors)
        report.added_sites = sorted(after - before)
        if not bool(self.settings.get("gallery_rules_enabled", True)):
            for site_id in report.attempted_sites:
                report.blocked_sites.append(
                    (site_id, "规则加载功能已关闭（gallery_rules_enabled=false）")
                )
            return
        for site_id in report.attempted_sites:
            if site_id in after:
                continue
            try:
                allowed = registry.is_site_allowed(site_id)
            except Exception:
                allowed = True
            reason = (
                "被站点白名单/黑名单过滤"
                if not allowed
                else "规则未通过加载校验（详见 registry_errors）"
            )
            report.blocked_sites.append((site_id, reason))

    def scan_draft_files(
        self, target: Path | None = None
    ) -> list[DraftFileInfo]:
        """List draft files with a status for the import/convert panel."""
        draft = self.draft_dir()
        rules_root = Path(target) if target is not None else self.rule_target_dir()
        if not draft.is_dir():
            return []
        items: list[DraftFileInfo] = []
        for path in sorted(draft.rglob("*")):
            if not path.is_file():
                continue
            try:
                relative = path.relative_to(draft)
            except ValueError:
                relative = Path(path.name)
            if any(part.startswith(".") for part in relative.parts):
                continue
            source = relative.as_posix()
            suffix = path.suffix.lower()
            info = DraftFileInfo(
                path=path,
                relative=source,
                suffix=suffix,
                size=path.stat().st_size if path.exists() else 0,
                status="已跳过",
            )
            if suffix == ".py":
                data, error = _py_payload(path)
                site_id = _read_adapter_id(path)
                info.site_id = site_id
                info.mode = "py"
                target_path = rules_root / f"{site_id or path.stem}.py"
                info.target = target_path.name
                if error:
                    info.status = "需手动调整"
                    info.reason = error
                elif not target_path.exists():
                    info.status = "可导入"
                else:
                    try:
                        same = target_path.read_bytes() == (data or b"")
                    except Exception:
                        same = False
                    info.status = "已导入" if same else "同名已存在"
                    info.reason = "覆盖同名规则后可更新"
            elif suffix == ".json":
                payload, site_id, error = _rule_payload(path)
                info.site_id = site_id
                info.mode = "json"
                target_path = rules_root / path.name
                info.target = target_path.name
                if error:
                    info.status = "需手动调整"
                    info.reason = error
                elif not target_path.exists():
                    info.status = "可导入"
                else:
                    info.status = "已导入"
                    info.reason = "覆盖同名规则后可更新"
            elif suffix in _DRAFT_SOURCE_SUFFIXES:
                try:
                    analysis = analyze_draft_source(path)
                except Exception as exc:
                    info.status = "需手动调整"
                    info.reason = f"源码分析失败：{exc}"
                    continue
                info.site_id = analysis.site_id
                info.mode = analysis.mode
                info.target = f"{analysis.site_id}.py"
                if not analysis.base_url or not analysis.request_url:
                    info.status = "需手动调整"
                    info.reason = "未识别基础地址或请求地址"
                elif (rules_root / info.target).exists():
                    info.status = "已生成"
                    info.reason = "规则目录已存在同名适配器"
                else:
                    info.status = "可自动转换"
                    info.reason = (
                        f"识别为 {analysis.mode} 列表，"
                        f"每页约 {analysis.page_size} 条"
                    )
            else:
                info.reason = "非规则/源码文件"
            items.append(info)
        return items

    def manual_defaults(self, path: Path) -> ManualRuleOptions:
        return _manual_defaults(Path(path))

    def preview_manual_rule(
        self,
        path: Path,
        options: ManualRuleOptions,
    ) -> ManualRulePreview:
        """Render manual parameters without writing anything."""
        path = Path(path)
        draft = self.draft_dir()
        try:
            resolved = path.resolve()
            relative = resolved.relative_to(draft.resolve())
        except Exception:
            return ManualRulePreview(
                path=path,
                site_id="",
                filename="",
                content="",
                output_format=options.output_format,
                mode=options.mode,
                error="文件不在草稿目录内",
            )
        if resolved.suffix.lower() not in _DRAFT_SOURCE_SUFFIXES:
            return ManualRulePreview(
                path=path,
                site_id="",
                filename="",
                content="",
                output_format=options.output_format,
                mode=options.mode,
                error="手动转换仅适用于源码草稿；.py/.json 请直接自动导入",
            )
        try:
            base = analyze_draft_source(resolved)
        except Exception as exc:
            return ManualRulePreview(
                path=path,
                site_id="",
                filename="",
                content="",
                output_format=options.output_format,
                mode=options.mode,
                error=f"源码分析失败：{exc}",
            )
        analysis = options.merge(base)
        site_id = _site_id_from_stem(analysis.site_id or path.stem)
        if not analysis.base_url.startswith(("http://", "https://")):
            return ManualRulePreview(
                path=path,
                site_id=site_id,
                filename="",
                content="",
                output_format=options.output_format,
                mode=analysis.mode,
                error="基础地址必须以 http:// 或 https:// 开头",
            )
        if not analysis.request_url.startswith(("http://", "https://")):
            return ManualRulePreview(
                path=path,
                site_id=site_id,
                filename="",
                content="",
                output_format=options.output_format,
                mode=analysis.mode,
                error="请求地址必须以 http:// 或 https:// 开头",
            )
        output = (options.output_format or "py").lower()
        if output not in ("py", "json"):
            output = "py"
        try:
            if output == "json":
                payload = _json_rule_payload(analysis, site_id)
                content = (
                    json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
                )
                filename = f"{site_id}.json"
            else:
                content = render_draft_adapter(
                    analysis,
                    site_id,
                    basic_only=bool(options.basic_only),
                )
                compile(content, f"<manual {site_id}>", "exec")
                filename = f"{site_id}.py"
        except Exception as exc:
            return ManualRulePreview(
                path=path,
                site_id=site_id,
                filename="",
                content="",
                output_format=output,
                mode=analysis.mode,
                error=f"生成预览失败：{exc}",
            )
        return ManualRulePreview(
            path=path,
            site_id=site_id,
            filename=filename,
            content=content,
            output_format=output,
            mode=analysis.mode,
        )

    def write_manual_rule(
        self,
        path: Path,
        options: ManualRuleOptions,
        target: Path | None = None,
        *,
        overwrite: bool = False,
    ) -> DraftImportReport:
        """Write a previewed manual rule, reload and report the outcome."""
        preview = self.preview_manual_rule(path, options)
        rules_root = Path(target) if target is not None else self.rule_target_dir()
        draft = self.draft_dir()
        report = DraftImportReport(draft=draft, target=rules_root)
        source = ""
        try:
            source = Path(path).resolve().relative_to(draft.resolve()).as_posix()
        except Exception:
            source = Path(path).name
        if preview.error:
            report.failed.append((source, preview.error))
            return report
        try:
            rules_root.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            report.failed.append((str(rules_root), f"无法创建目标目录：{exc}"))
            return report
        result = self._write_rule_file(
            rules_root,
            Path(preview.filename),
            preview.content.encode("utf-8"),
            set(),
            overwrite,
        )
        if isinstance(result, tuple):
            if result[0] in ("same", "exists"):
                report.attempted_sites.append(preview.site_id)
            self._record_written(report, source, result, set(), "generated")
        else:
            report.attempted_sites.append(preview.site_id)
            report.generated.append(
                (
                    source,
                    result,
                    preview.site_id,
                    f"manual/{preview.mode}/{preview.output_format}",
                )
            )
        self._reload_after_write(report)
        return report

    def export_diff(self, report: UpstreamReport, path: Path) -> None:
        header = (
            f"# Upstream diff: {report.owner}/{report.repo}@{report.branch}\n"
            f"# paths: {', '.join(report.prefixes) or '(all)'}\n"
            f"# checked_at: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(report.checked_at))}\n"
            f"# changes: {len(report.changes)}\n\n"
        )
        Path(path).write_text(
            header + report.full_diff, encoding="utf-8", newline=""
        )


def refresh_gallery_after_import(ctx, report: DraftImportReport) -> list[str]:
    """Refresh the site dropdown and the “站点规则目录 X 个站点” label.

    Runs on the GUI thread.  The label lives on the settings page, the
    dropdown on the gallery page; both must be refreshed even when no site was
    added (for example every draft file was skipped), otherwise the UI keeps
    showing a stale count after an import.
    """
    window = getattr(ctx, "window", None)
    page = getattr(window, "gallery_page", None)
    settings_page = getattr(window, "settings_page", None)
    added = list(report.added_sites)
    if page is not None:
        try:
            keep = str(getattr(page, "_site_id", "") or "")
            page.reload_sites(keep=keep, reload_content=False)
            if added:
                page.select_site(added[0])
        except Exception:
            log.debug("gallery page refresh after import failed", exc_info=True)
    if settings_page is not None:
        update = getattr(settings_page, "_update_rules_status", None)
        if callable(update):
            try:
                update()
            except Exception:
                log.debug("rules status refresh failed", exc_info=True)
    return added


def open_upstream_dialog(ctx, parent=None) -> None:
    from ..widgets.upstream_dialog import UpstreamUpdateDialog

    dialog = UpstreamUpdateDialog(ctx, parent)
    dialog.exec()
