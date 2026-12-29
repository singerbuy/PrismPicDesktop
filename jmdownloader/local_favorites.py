"""Local (device) favourite albums, merged with the JM account favourite list."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .config import LOCAL_FAVORITES_FILE
from .models import AlbumSummary

log = logging.getLogger(__name__)


@dataclass
class LocalFavorite:
    album_id: str
    title: str = ""
    author: str = ""
    tags: list[str] = field(default_factory=list)
    cover_url: str = ""
    # "local": explicitly favourited on this device (can be pushed to account)
    # "account": mirrored from the account favourite list
    source: str = "local"
    in_account: bool = False
    added_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    synced_at: float = 0.0

    @property
    def display_title(self) -> str:
        return self.title.strip() or f"JM {self.album_id}"

    @property
    def is_local_only(self) -> bool:
        return self.source == "local" and not self.in_account

    def to_summary(self) -> AlbumSummary:
        return AlbumSummary(
            id=str(self.album_id),
            title=self.title,
            author=self.author,
            tags=list(self.tags),
            cover_url=self.cover_url,
            is_favorite=True,
        )

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "LocalFavorite":
        return cls(
            album_id=str(data.get("album_id", "")),
            title=str(data.get("title", "")),
            author=str(data.get("author", "")),
            tags=[str(tag) for tag in (data.get("tags") or []) if str(tag).strip()],
            cover_url=str(data.get("cover_url", "")),
            source="account" if data.get("source") == "account" else "local",
            in_account=bool(data.get("in_account", False)),
            added_at=float(data.get("added_at", 0) or time.time()),
            updated_at=float(data.get("updated_at", 0) or time.time()),
            synced_at=float(data.get("synced_at", 0) or 0),
        )


class LocalFavoritesStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or LOCAL_FAVORITES_FILE
        self._lock = threading.RLock()
        self._entries: dict[str, LocalFavorite] = {}
        self.load()

    # -- persistence -----------------------------------------------------
    def load(self) -> None:
        with self._lock:
            self._entries = {}
            try:
                if not self.path.exists():
                    return
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                items = raw.get("entries", raw) if isinstance(raw, dict) else raw
                for item in items or []:
                    if not isinstance(item, dict):
                        continue
                    entry = LocalFavorite.from_dict(item)
                    if entry.album_id:
                        self._entries[entry.album_id] = entry
            except Exception as exc:
                log.warning("failed to load local favourites: %s", exc)

    def save(self) -> None:
        with self._lock:
            snapshot = [entry.to_dict() for entry in self._sorted()]
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                temporary = self.path.with_name(
                    f".{self.path.name}.{uuid.uuid4().hex}.tmp"
                )
                temporary.write_text(
                    json.dumps(
                        {"version": 1, "entries": snapshot},
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
                os.replace(temporary, self.path)
            except Exception as exc:
                log.warning("failed to save local favourites: %s", exc)

    # -- queries ---------------------------------------------------------
    def _sorted(self) -> list[LocalFavorite]:
        return sorted(
            self._entries.values(),
            key=lambda entry: (entry.added_at, entry.updated_at),
            reverse=True,
        )

    def list(self) -> list[LocalFavorite]:
        with self._lock:
            return list(self._sorted())

    def get(self, album_id: str) -> LocalFavorite | None:
        with self._lock:
            return self._entries.get(str(album_id))

    def contains(self, album_id: str) -> bool:
        with self._lock:
            return str(album_id) in self._entries

    def count(self) -> int:
        with self._lock:
            return len(self._entries)

    def local_only(self) -> list[LocalFavorite]:
        with self._lock:
            return [entry for entry in self._sorted() if entry.is_local_only]

    # -- mutations -------------------------------------------------------
    @staticmethod
    def _apply_summary(entry: LocalFavorite, album: AlbumSummary) -> bool:
        changed = False
        values = {
            "title": album.title or "",
            "author": album.author or "",
            "tags": list(album.tags or []),
            "cover_url": album.cover_url or "",
        }
        for name, value in values.items():
            if getattr(entry, name) != value and value:
                setattr(entry, name, value)
                changed = True
        return changed

    def upsert_local(self, album: AlbumSummary, *, in_account: bool = False) -> LocalFavorite:
        """Add/refresh an album explicitly favourited by the user on this device."""
        with self._lock:
            album_id = str(album.id)
            now = time.time()
            entry = self._entries.get(album_id)
            if entry is None:
                entry = LocalFavorite(
                    album_id=album_id,
                    title=album.title or "",
                    author=album.author or "",
                    tags=list(album.tags or []),
                    cover_url=album.cover_url or "",
                    source="local",
                    in_account=in_account,
                    added_at=now,
                    updated_at=now,
                )
                self._entries[album_id] = entry
            else:
                self._apply_summary(entry, album)
                entry.source = "local"
                entry.in_account = bool(in_account or entry.in_account)
                entry.updated_at = now
            self.save()
            return entry

    def set_in_account(self, album_id: str, value: bool) -> None:
        """Update account membership without discarding an explicit local favourite."""
        with self._lock:
            key = str(album_id)
            entry = self._entries.get(key)
            if entry is None:
                return
            entry.in_account = bool(value)
            entry.updated_at = time.time()
            if not value and entry.source == "account":
                self._entries.pop(key, None)
            self.save()

    def upsert_account(self, album: AlbumSummary) -> tuple[LocalFavorite, bool]:
        """Merge one account favourite; returns (entry, newly_added)."""
        with self._lock:
            album_id = str(album.id)
            now = time.time()
            entry = self._entries.get(album_id)
            added = False
            if entry is None:
                entry = LocalFavorite(
                    album_id=album_id,
                    title=album.title or "",
                    author=album.author or "",
                    tags=list(album.tags or []),
                    cover_url=album.cover_url or "",
                    source="account",
                    in_account=True,
                    added_at=now,
                    updated_at=now,
                    synced_at=now,
                )
                self._entries[album_id] = entry
                added = True
            else:
                self._apply_summary(entry, album)
                entry.in_account = True
                entry.updated_at = now
                entry.synced_at = now
            return entry, added

    def mark_in_account(self, album_id: str, value: bool = True) -> None:
        with self._lock:
            entry = self._entries.get(str(album_id))
            if entry is None:
                return
            entry.in_account = bool(value)
            entry.synced_at = time.time()
            self.save()

    def remove(self, album_id: str) -> bool:
        with self._lock:
            removed = self._entries.pop(str(album_id), None) is not None
            if removed:
                self.save()
            return removed

    def merge_account_page(self, albums) -> tuple[int, int]:
        """Merge a page of account favourites without deleting anything."""
        with self._lock:
            added = updated = 0
            for album in albums or []:
                _entry, is_new = self.upsert_account(album)
                if is_new:
                    added += 1
                else:
                    updated += 1
            if added or updated:
                self.save()
            return added, updated

    def sync_account(self, albums, *, remove_missing: bool = True) -> dict:
        """Merge the full account favourite list and drop stale mirrors.

        Entries that the user explicitly favourited locally (``source=local``)
        are kept even if they are not on the account yet; the caller can push
        them with :meth:`local_only`.
        """
        with self._lock:
            account_ids = {str(album.id) for album in albums or []}
            added = updated = 0
            for album in albums or []:
                _entry, is_new = self.upsert_account(album)
                if is_new:
                    added += 1
                else:
                    updated += 1
            removed = 0
            if remove_missing:
                for album_id, entry in list(self._entries.items()):
                    if entry.source == "account" and album_id not in account_ids:
                        self._entries.pop(album_id, None)
                        removed += 1
            if added or updated or removed:
                self.save()
            return {"added": added, "updated": updated, "removed": removed}

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self.save()
