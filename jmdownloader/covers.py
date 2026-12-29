"""Asynchronous, disk-cached album cover loader."""
from __future__ import annotations

import hashlib
import logging
import threading
from pathlib import Path
from typing import Callable

import requests
from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal, Slot
from PySide6.QtGui import QPixmap

from .config import COVER_CACHE_DIR, ensure_dirs
from .net.proxy import shared_resolver
from .service import JMService

log = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)


class CoverSignals(QObject):
    loaded = Signal(str, bytes)
    finished = Signal(str)


class CoverTask(QRunnable):
    def __init__(self, key: str, album_id: str, preferred: str, signals: CoverSignals, stop_event: threading.Event):
        super().__init__()
        self.key = key
        self.album_id = album_id
        self.preferred = preferred
        self.signals = signals
        self.stop_event = stop_event
        self.setAutoDelete(False)

    @Slot()
    def run(self) -> None:
        try:
            self._run()
        finally:
            self.signals.finished.emit(self.key)

    def _run(self) -> None:
        data = self._load_disk()
        if data is None:
            data = b""
            headers = {
                "User-Agent": USER_AGENT,
                "Referer": "https://18comic.vip/",
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            }
            # Resolve the route per request so a proxy enabled after launch
            # (or a manual proxy configured in the app) applies immediately.
            # ``trust_env`` is disabled because the resolver already merges the
            # Windows registry and the process environment.
            try:
                proxies = shared_resolver().proxies_for(
                    JMService.cover_candidates(self.album_id, self.preferred)[0]
                )
            except Exception:
                proxies = None
            session = requests.Session()
            session.trust_env = False
            try:
                for url in JMService.cover_candidates(self.album_id, self.preferred)[:3]:
                    if self.stop_event.is_set():
                        break
                    try:
                        resp = session.get(
                            url, headers=headers, timeout=(2, 5), proxies=proxies
                        )
                        if resp.status_code == 200 and len(resp.content) > 600:
                            if _looks_like_image(resp.content):
                                data = resp.content
                                self._save_disk(data)
                                break
                    except Exception:
                        continue
            finally:
                try:
                    session.close()
                except Exception:
                    pass
        self.signals.loaded.emit(self.key, data)

    def _disk_path(self) -> Path:
        digest = hashlib.sha1(self.key.encode("utf-8")).hexdigest()[:16]
        album = "".join(ch for ch in self.album_id if ch.isdigit()) or "x"
        return COVER_CACHE_DIR / f"{album}_{digest}.img"

    def _load_disk(self) -> bytes | None:
        try:
            path = self._disk_path()
            if path.exists() and path.stat().st_size > 600:
                data = path.read_bytes()
                if _looks_like_image(data):
                    return data
        except Exception:
            pass
        return None

    def _save_disk(self, data: bytes) -> None:
        try:
            ensure_dirs()
            tmp = self._disk_path().with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(self._disk_path())
        except Exception:
            pass


class CoverLoader(QObject):
    """Singleton cover cache shared by every card.

    Callbacks always execute on the GUI thread.
    """

    _instance: "CoverLoader | None" = None

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(6)
        self._signals = CoverSignals()
        self._signals.loaded.connect(self._on_loaded)
        self._signals.finished.connect(self._task_finished)
        self._tasks: dict[str, CoverTask] = {}
        self._stop_event = threading.Event()
        self._pending: dict[str, list[Callable]] = {}
        self._pixmaps: dict[str, QPixmap] = {}
        self._lock = threading.Lock()
        ensure_dirs()

    @classmethod
    def instance(cls) -> "CoverLoader":
        if cls._instance is None:
            cls._instance = CoverLoader()
        return cls._instance

    def request(
        self,
        album_id: str,
        preferred: str = "",
        size: str = "_3x4",
        callback: Callable[[QPixmap | None], None] | None = None,
    ) -> None:
        album_id = str(album_id or "").strip()
        if not album_id:
            if callback:
                callback(None)
            return
        key = f"{album_id}|{size if not preferred else preferred}"
        if self._stop_event.is_set():
            if callback:
                callback(None)
            return
        if key in self._pixmaps:
            if callback:
                callback(self._pixmaps[key])
            return
        if callback:
            with self._lock:
                self._pending.setdefault(key, []).append(callback)
        with self._lock:
            already_pending = key in self._pending and len(self._pending[key]) > (1 if callback else 0)
        if already_pending:
            return
        task = CoverTask(key, album_id, preferred, self._signals, self._stop_event)
        self._tasks[key] = task
        self._pool.start(task)

    @Slot(str)
    def _task_finished(self, key: str) -> None:
        self._tasks.pop(key, None)

    @Slot(str, bytes)
    def _on_loaded(self, key: str, data: bytes) -> None:
        pixmap: QPixmap | None = None
        if data:
            candidate = QPixmap()
            if candidate.loadFromData(data):
                pixmap = candidate
                self._pixmaps[key] = candidate
        with self._lock:
            callbacks = self._pending.pop(key, [])
        for callback in callbacks:
            try:
                callback(pixmap)
            except RuntimeError:
                continue
            except Exception:
                log.debug("cover callback failed", exc_info=True)

    def clear_memory_cache(self) -> None:
        self._pixmaps.clear()

    def shutdown(self) -> None:
        self._stop_event.set()
        self._pool.clear()
        self._pool.waitForDone(1200)


def _looks_like_image(data: bytes) -> bool:
    if len(data) < 24:
        return False
    return (
        data[:3] == b"\xff\xd8\xff"
        or data[:8] == b"\x89PNG\r\n\x1a\n"
        or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
        or data[:6] in (b"GIF87a", b"GIF89a")
    )
