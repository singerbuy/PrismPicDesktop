"""Persisted online-reading history (one record per album)."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .config import DATA_DIR

log = logging.getLogger(__name__)

READING_HISTORY_FILE = DATA_DIR / "reading_history.json"


@dataclass
class ReadingHistoryEntry:
    album_id: str
    album_title: str = ""
    cover_url: str = ""
    chapter_photo_id: str = ""
    chapter_index: int = 0
    chapter_name: str = ""
    page_index: int = 0
    offset: int = 0
    updated_at: float = field(default_factory=time.time)
    # "local" or "account" (account entries come from the watch list and may
    # not have a chapter/position yet).
    source: str = "local"

    @property
    def title(self) -> str:
        return self.album_title.strip() or f"JM {self.album_id}"

    @property
    def chapter_title(self) -> str:
        return self.chapter_name.strip() or f"第 {self.chapter_index + 1} 话"

    @property
    def updated_text(self) -> str:
        try:
            return time.strftime("%Y-%m-%d %H:%M", time.localtime(self.updated_at))
        except Exception:
            return ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "ReadingHistoryEntry":
        return cls(
            album_id=str(data.get("album_id", "")),
            album_title=str(data.get("album_title", "")),
            cover_url=str(data.get("cover_url", "")),
            chapter_photo_id=str(data.get("chapter_photo_id", "")),
            chapter_index=int(data.get("chapter_index", 0) or 0),
            chapter_name=str(data.get("chapter_name", "")),
            page_index=int(data.get("page_index", 0) or 0),
            offset=max(0, int(data.get("offset", 0) or 0)),
            updated_at=float(data.get("updated_at", time.time()) or time.time()),
            source="account" if data.get("source") == "account" else "local",
        )


class ReadingHistoryStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or READING_HISTORY_FILE
        self._lock = threading.RLock()
        self._entries: dict[str, ReadingHistoryEntry] = {}
        self.load()

    def load(self) -> None:
        with self._lock:
            self._entries = {}
            try:
                if not self.path.exists():
                    return
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                items = raw.get("entries", raw) if isinstance(raw, dict) else raw
                for item in items:
                    entry = ReadingHistoryEntry.from_dict(item)
                    if entry.album_id:
                        self._entries[entry.album_id] = entry
            except Exception as exc:
                log.warning("failed to load reading history: %s", exc)

    def save(self) -> None:
        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                payload = {
                    "version": 1,
                    "entries": [entry.to_dict() for entry in self.list()],
                }
                temp = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
                temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(temp, self.path)
            except Exception as exc:
                log.warning("failed to save reading history: %s", exc)

    def list(self) -> list[ReadingHistoryEntry]:
        with self._lock:
            return sorted(self._entries.values(), key=lambda entry: entry.updated_at, reverse=True)

    def get(self, album_id: str) -> ReadingHistoryEntry | None:
        with self._lock:
            return self._entries.get(str(album_id))

    def record(
        self,
        album_id: str,
        album_title: str,
        cover_url: str,
        chapter_photo_id: str,
        chapter_index: int,
        chapter_name: str,
        page_index: int = 0,
        offset: int = 0,
    ) -> ReadingHistoryEntry:
        with self._lock:
            entry = ReadingHistoryEntry(
                album_id=str(album_id),
                album_title=album_title,
                cover_url=cover_url,
                chapter_photo_id=str(chapter_photo_id),
                chapter_index=int(chapter_index),
                chapter_name=chapter_name,
                page_index=max(0, int(page_index)),
                offset=max(0, int(offset)),
                updated_at=time.time(),
            )
            self._entries[entry.album_id] = entry
            self.save()
            return entry

    def update_position(
        self,
        album_id: str,
        chapter_photo_id: str,
        chapter_index: int,
        chapter_name: str,
        page_index: int,
        offset: int,
    ) -> None:
        with self._lock:
            entry = self._entries.get(str(album_id))
            if entry is None:
                return
            entry.chapter_photo_id = str(chapter_photo_id)
            entry.chapter_index = int(chapter_index)
            entry.chapter_name = chapter_name
            entry.page_index = max(0, int(page_index))
            entry.offset = max(0, int(offset))
            entry.updated_at = time.time()
            self.save()

    def remove(self, album_id: str) -> None:
        with self._lock:
            self._entries.pop(str(album_id), None)
            self.save()

    def merge_account(self, entries: list[Any]) -> dict:
        """Merge account watch-list albums into the local history.

        Local reading positions always win; account entries only add missing
        albums or fill in title/cover metadata.  Nothing is deleted from the
        local history.
        """
        with self._lock:
            added = updated = 0
            for album in entries or []:
                album_id = str(getattr(album, "id", "") or "").strip()
                if not album_id:
                    continue
                title = str(getattr(album, "title", "") or "")
                cover = str(getattr(album, "cover_url", "") or "")
                existing = self._entries.get(album_id)
                if existing is None:
                    self._entries[album_id] = ReadingHistoryEntry(
                        album_id=album_id,
                        album_title=title,
                        cover_url=cover,
                        updated_at=time.time(),
                        source="account",
                    )
                    added += 1
                    continue
                changed = False
                if title and not existing.album_title:
                    existing.album_title = title
                    changed = True
                if cover and not existing.cover_url:
                    existing.cover_url = cover
                    changed = True
                if existing.source == "":
                    existing.source = "local"
                    changed = True
                if changed:
                    updated += 1
            if added or updated:
                self.save()
            return {"added": added, "updated": updated}

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self.save()
