"""Local Chinese tag dictionary: lazy loading, translation and suggestions."""
from __future__ import annotations

import bisect
import json
import logging
import shutil
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, Qt, Signal

from ..config import TAG_DICT_FILE, resource_path

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class TagSuggestion:
    tag: str
    translation: str = ""
    source: str = "local"

    @property
    def display(self) -> str:
        return f"{self.tag}    {self.translation}" if self.translation else self.tag


def normalize_tag(text: str) -> str:
    """Case/underscore-insensitive comparison form."""
    return " ".join(str(text or "").replace("_", " ").lower().split())


class TagTranslationStore(QObject):
    """A lazily loaded ``{"tag": "中文"}`` dictionary.

    Missing files are not an error: ``count`` stays 0 and the UI simply has no
    suggestions/translations to show.
    """

    ready = Signal()
    changed = Signal()

    def __init__(self, settings, path: Path | None = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._settings = settings
        self._path = Path(path) if path else None
        self._lock = threading.RLock()
        self._by_norm: dict[str, tuple[str, str]] = {}
        self._keys: list[str] = []
        self._loaded = False
        self._loading = False
        self._error = ""

    # -- state -----------------------------------------------------------
    @property
    def loaded(self) -> bool:
        return self._loaded

    @property
    def count(self) -> int:
        with self._lock:
            return len(self._by_norm)

    @property
    def path(self) -> Path | None:
        with self._lock:
            return self._path

    @property
    def error(self) -> str:
        with self._lock:
            return self._error

    def resolve_path(self) -> Path | None:
        candidates: list[Path] = []
        custom = (
            str(self._settings.get("gallery_tags_cn_path", "") or "").strip()
            if self._settings is not None
            else ""
        )
        if custom:
            candidates.append(Path(custom).expanduser())
        if self._path is not None:
            candidates.append(self._path)
        app_dir = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else None
        candidates.extend(
            [
                TAG_DICT_FILE,
                Path.cwd() / "all_tags_cn.json",
                Path.cwd() / "PrismPicData" / "all_tags_cn.json",
                resource_path("all_tags_cn.json"),
                Path(__file__).resolve().parents[1] / "assets" / "all_tags_cn.json",
            ]
        )
        if app_dir is not None:
            candidates.extend(
                [
                    app_dir / "all_tags_cn.json",
                    app_dir / "PrismPicData" / "all_tags_cn.json",
                ]
            )
        for candidate in candidates:
            try:
                if candidate.is_file() and candidate.stat().st_size > 2:
                    return candidate
            except Exception:
                continue
        return None

    # -- loading ---------------------------------------------------------
    def ensure_loaded(self, *, background: bool = True, force: bool = False) -> None:
        with self._lock:
            if not force and (self._loaded or self._loading):
                return
            self._loading = True
            self._loaded = False
            self._error = ""
        if not background:
            self._load_now()
            return
        thread = threading.Thread(
            target=self._load_now, name="jm-tag-dict", daemon=True
        )
        thread.start()

    def attach_settings(self, settings) -> None:
        with self._lock:
            self._settings = settings

    def reload(self, path: Path | None = None) -> None:
        with self._lock:
            if path is not None:
                self._path = Path(path)
            self._loaded = False
            self._loading = False
            self._error = ""
        self.ensure_loaded(background=False)
        self.changed.emit()

    def _load_now(self) -> None:
        try:
            path = self.resolve_path()
            if path is None:
                with self._lock:
                    self._path = None
                    self._by_norm = {}
                    self._keys = []
                    self._loaded = True
                    self._loading = False
                    self._error = "未找到 all_tags_cn.json"
                self.ready.emit()
                return
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("词库必须是 {tag: 中文} 形式的 JSON 对象")
            by_norm: dict[str, tuple[str, str]] = {}
            for key, value in raw.items():
                tag = str(key or "").strip()
                cn = str(value or "").strip()
                if not tag:
                    continue
                normalized = normalize_tag(tag)
                if not normalized:
                    continue
                # Prefer a real underscore tag over a spaced duplicate.
                previous = by_norm.get(normalized)
                if previous is None or ("_" in tag and "_" not in previous[0]):
                    by_norm[normalized] = (tag, cn)
            with self._lock:
                self._path = path
                self._by_norm = by_norm
                self._keys = sorted(by_norm.keys())
                self._loaded = True
                self._loading = False
                self._error = ""
            log.info("tag dictionary loaded: %s entries from %s", len(by_norm), path)
        except Exception as exc:
            log.warning("tag dictionary load failed: %s", exc)
            with self._lock:
                self._loaded = True
                self._loading = False
                self._error = f"词库加载失败：{exc}"
                self._by_norm = {}
                self._keys = []
        self.ready.emit()

    def import_file(self, source: Path) -> tuple[int, str]:
        """Validate and install a dictionary as DATA_DIR/all_tags_cn.json."""
        source = Path(source)
        try:
            raw = json.loads(source.read_text(encoding="utf-8"))
        except Exception as exc:
            return 0, f"无法读取词库：{exc}"
        if not isinstance(raw, dict) or not raw:
            return 0, "词库必须是 {tag: 中文} 形式的非空 JSON 对象"
        try:
            TAG_DICT_FILE.parent.mkdir(parents=True, exist_ok=True)
            if source.resolve() != TAG_DICT_FILE.resolve():
                shutil.copyfile(source, TAG_DICT_FILE)
        except Exception as exc:
            return 0, f"写入词库失败：{exc}"
        self.reload(TAG_DICT_FILE)
        self.changed.emit()
        return self.count, "词库已导入"

    # -- lookups ---------------------------------------------------------
    def translate(self, tag: str) -> str:
        normalized = normalize_tag(tag)
        if not normalized:
            return ""
        with self._lock:
            entry = self._by_norm.get(normalized)
            return entry[1] if entry else ""

    def display(self, tag: str, *, max_len: int = 0) -> str:
        translation = self.translate(tag)
        text = f"{tag}（{translation}）" if translation else str(tag or "")
        if max_len > 0 and len(text) > max_len:
            text = text[: max_len - 1] + "…"
        return text

    def suggest(self, text: str, limit: int = 12) -> list[TagSuggestion]:
        query = normalize_tag(text)
        if not query:
            return []
        limit = max(1, int(limit))
        with self._lock:
            by_norm = self._by_norm
            keys = self._keys

        ranked: dict[str, tuple[int, int, TagSuggestion]] = {}

        def add(key: str, rank: int) -> None:
            entry = by_norm.get(key)
            if entry is None:
                return
            tag, cn = entry
            current = ranked.get(tag)
            score = (rank, len(key))
            if current is None or score < (current[0], current[1]):
                ranked[tag] = (
                    score[0],
                    score[1],
                    TagSuggestion(tag=tag, translation=cn),
                )

        start = bisect.bisect_left(keys, query)
        index = start
        while index < len(keys) and keys[index].startswith(query):
            add(keys[index], 1 if keys[index] != query else 0)
            index += 1
            if len(ranked) >= limit * 3:
                break

        if len(ranked) < limit:
            for key in keys:
                if query in key and not key.startswith(query):
                    add(key, 2)
                    if len(ranked) >= limit * 3:
                        break

        if len(ranked) < limit:
            lowered = query
            for norm, (tag, cn) in by_norm.items():
                if cn and lowered in cn.lower():
                    current = ranked.get(tag)
                    if current is None:
                        ranked[tag] = (3, len(norm), TagSuggestion(tag, cn))
                    if len(ranked) >= limit * 3:
                        break

        ordered = sorted(ranked.values(), key=lambda item: (item[0], item[1], item[2].tag.lower()))
        return [item[2] for item in ordered[:limit]]


# ---------------------------------------------------------------------------
# Process-wide store so translation applies to every page, not just gallery.
# ---------------------------------------------------------------------------
_shared_store: TagTranslationStore | None = None


def shared_tag_store(settings=None) -> TagTranslationStore:
    """Return the single application-wide tag translation store."""
    global _shared_store
    if _shared_store is None:
        _shared_store = TagTranslationStore(settings) if settings is not None else TagTranslationStore(None)
    elif settings is not None:
        _shared_store.attach_settings(settings)
    return _shared_store


def translate_tag(tag: str) -> str:
    return shared_tag_store().translate(tag)


def display_tag(tag: str, *, max_len: int = 0) -> str:
    return shared_tag_store().display(tag, max_len=max_len)


def connect_tag_refresh(receiver: QObject, callback) -> None:
    """Subscribe a widget to dictionary load/import/reload events."""
    store = shared_tag_store()
    signals = (store.ready, store.changed)
    for signal in signals:
        try:
            signal.connect(callback, Qt.ConnectionType.UniqueConnection)
        except Exception:
            pass

    def cleanup(*_args) -> None:
        for signal in signals:
            try:
                signal.disconnect(callback)
            except Exception:
                pass

    try:
        receiver.destroyed.connect(cleanup)
    except Exception:
        pass
