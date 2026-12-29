"""Persistent cache for gallery originals and directly downloadable videos.

Thumbnails already have their own bounded disk cache.  This cache covers the
full-size media opened by the viewer so revisiting a gallery post does not
download the same image or MP4 again.
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
from pathlib import Path


class GalleryMediaCache:
    def __init__(self, settings, directory: Path) -> None:
        self.settings = settings
        self.directory = Path(directory)
        self._lock = threading.Lock()
        self._last_trim = 0.0

    def _max_bytes(self) -> int:
        try:
            mb = int(self.settings.get("gallery_media_cache_mb", 2048) or 2048)
        except Exception:
            mb = 2048
        return max(64, min(32768, mb)) * 1024 * 1024

    @staticmethod
    def _site_dir(site: str) -> str:
        cleaned = "".join(
            char for char in (site or "site") if char.isalnum() or char in "-_"
        )
        return cleaned or "site"

    def _key(self, site: str, url: str) -> str:
        return hashlib.sha1(f"{site}\0{url}".encode("utf-8")).hexdigest()

    def path_for(self, site: str, url: str, ext: str) -> Path:
        suffix = (ext or "bin").lower().lstrip(".") or "bin"
        if len(suffix) > 8 or not suffix.isalnum():
            suffix = "bin"
        return (
            self.directory
            / self._site_dir(site)
            / f"{self._key(site, url)}.{suffix}"
        )

    def get(self, site: str, url: str, ext: str) -> bytes | None:
        if not url:
            return None
        path = self.path_for(site, url, ext)
        try:
            if path.exists() and path.stat().st_size > 8:
                data = path.read_bytes()
                try:
                    os.utime(path, None)
                except Exception:
                    pass
                return data
        except Exception:
            return None
        return None

    def has(self, site: str, url: str, ext: str) -> bool:
        try:
            path = self.path_for(site, url, ext)
            return path.exists() and path.stat().st_size > 8
        except Exception:
            return False

    def put(self, site: str, url: str, ext: str, data: bytes) -> Path | None:
        if not data or not url:
            return None
        path = self.path_for(site, url, ext)
        with self._lock:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                temporary = path.with_suffix(path.suffix + ".tmp")
                temporary.write_bytes(data)
                temporary.replace(path)
            except Exception:
                return None
            self._trim_locked()
        return path

    def trim(self) -> None:
        with self._lock:
            self._trim_locked()

    def _trim_locked(self) -> None:
        now = time.monotonic()
        if now - self._last_trim < 30.0:
            return
        self._last_trim = now
        try:
            files = [
                path
                for path in self.directory.rglob("*")
                if path.is_file() and not path.name.endswith(".tmp")
            ]
        except Exception:
            return
        total = 0
        entries: list[tuple[float, int, Path]] = []
        for path in files:
            try:
                stat = path.stat()
                total += stat.st_size
                entries.append((stat.st_mtime, stat.st_size, path))
            except Exception:
                continue
        limit = self._max_bytes()
        if total <= limit:
            return
        entries.sort(key=lambda item: item[0])
        for _mtime, size, path in entries:
            if total <= limit:
                break
            try:
                path.unlink()
                total -= size
            except Exception:
                pass
