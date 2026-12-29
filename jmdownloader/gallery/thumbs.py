"""Asynchronous thumbnail loading with memory and disk caches.

Thumbnails are fetched on a shared :class:`QThreadPool` with a per-image-host
rate limiter instead of the site API limiter.  The API limiters (0.3–1.1 s per
request) are intentionally strict for metadata calls, but applying them to
``files.yande.re`` / CDN images serialises a whole grid into one image every
second.  Images therefore use their own cheap per-host budget, a per-host
connection cap, and the shared :class:`HttpClient` connection pool / learned
proxy route cache.

Image decoding happens in the worker thread; only the cheap ``QImage`` →
``QPixmap`` conversion runs on the GUI thread, so a burst of thumbnails cannot
stall scrolling.  A finished batch logs (and emits) the wall-clock time from
the first request to the last completion.
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Qt, Signal, Slot
from PySide6.QtGui import QImage, QPixmap

from ..config import GALLERY_THUMB_DIR, ensure_dirs
from .http import HttpClient, url_host

log = logging.getLogger(__name__)

# Memory budget is tracked in decoded bytes rather than image count: a 4K
# screen with 2-4 columns needs ~1200-1800 px thumbnails, so counting images
# alone would allow several gigabytes of pixmaps to accumulate.
MAX_MEMORY_BYTES = 384 * 1024 * 1024
MAX_DISK_MB = 1024
DEFAULT_THREADS = 12
DEFAULT_INTERVAL = 0.02
DEFAULT_HOST_LIMIT = 12
MIN_EDGE = 240
MAX_EDGE = 1800
# Requests larger than this multiple of the already delivered edge trigger a
# re-decode (from disk cache when available) at a higher resolution.
UPGRADE_FACTOR = 1.18


def _decode_image_data(data: bytes) -> QImage:
    """Decode with Qt first, then fall back to Pillow for AVIF."""
    image = QImage.fromData(data)
    if not image.isNull():
        return image
    try:
        from io import BytesIO

        from PIL import Image

        with Image.open(BytesIO(data)) as source:
            rgba = source.convert("RGBA")
            width, height = rgba.size
            raw = rgba.tobytes("raw", "RGBA")
            converted = QImage(
                raw, width, height, QImage.Format.Format_RGBA8888
            )
            return converted.copy()
    except Exception:
        log.debug("thumbnail decode failed (Qt + Pillow)", exc_info=True)
        return QImage()


def _looks_like_image(data: bytes) -> bool:
    if len(data) < 24:
        return False
    return (
        data[:3] == b"\xff\xd8\xff"
        or data[:8] == b"\x89PNG\r\n\x1a\n"
        or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
        or data[:6] in (b"GIF87a", b"GIF89a")
        or data[:2] == b"BM"
        or (data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis"))
    )


def _clamp_int(value, low: int, high: int, default: int = 0) -> int:
    try:
        return max(low, min(high, int(value)))
    except Exception:
        return default


def _scale_for_bucket(image: QImage, bucket: int) -> QImage:
    """Downscale decode output in the worker to cap memory + paint cost.

    ``bucket`` is the longest device-pixel edge the card may paint.  Original
    images smaller than the bucket are kept untouched: upscaling here would
    only waste memory without adding detail.
    """
    edge = _clamp_int(bucket, MIN_EDGE, MAX_EDGE, 480)
    if image.width() <= edge and image.height() <= edge:
        return image
    return image.scaled(
        edge,
        edge,
        Qt.KeepAspectRatio,
        Qt.SmoothTransformation,
    )


def _pixmap_bytes(pixmap) -> int:
    try:
        dpr = max(1.0, float(pixmap.devicePixelRatioF()))
    except Exception:
        dpr = 1.0
    return max(1, int(pixmap.width() * dpr * pixmap.height() * dpr * 4))


@dataclass(frozen=True)
class ThumbnailBatchStats:
    """Timing for one burst of thumbnail requests."""

    label: str
    requested: int
    completed: int
    failed: int
    cache_hits: int
    network: int
    elapsed: float
    threads: int
    peak_concurrency: int
    host_limit: int = 0

    @property
    def total(self) -> int:
        """Images covered by this batch (network + memory-cache hits)."""
        return self.requested + self.cache_hits

    @property
    def average(self) -> float:
        return self.elapsed / max(1, self.total)

    def summary(self) -> str:
        return (
            f"{self.label}：{self.total} 张，耗时 {self.elapsed:.2f}s"
            f"（网络请求 {self.network}，完成 {self.completed}，失败 {self.failed}，"
            f"内存命中 {self.cache_hits}，工作线程峰值 {self.peak_concurrency}/{self.threads}）"
        )

    def tooltip(self) -> str:
        return (
            f"{self.summary()}\n"
            f"平均 {self.average * 1000:.0f} ms/张 · 从第一张发起计到全部完成\n"
            f"图片请求每域名并发上限 {self.host_limit}，连接池复用"
        )


class ThumbnailSignals(QObject):
    # QImage is copied across the thread boundary; QPixmap must stay on the GUI
    # thread, so the worker emits a decoded QImage (or None on failure).
    started = Signal(str)
    loaded = Signal(str, object)
    # key, success, whether an HTTP request was actually made
    finished = Signal(str, bool, bool)


class ThumbnailTask(QRunnable):
    def __init__(
        self,
        key: str,
        site_id: str,
        url: str,
        referer: str,
        bucket: int,
        http: HttpClient,
        signals: ThumbnailSignals,
        stop_event: threading.Event,
        *,
        edges: dict[str, int] | None = None,
        interval: float = DEFAULT_INTERVAL,
        host_limit: int = DEFAULT_HOST_LIMIT,
    ) -> None:
        super().__init__()
        self.key = key
        self.site_id = site_id
        self.url = url
        self.referer = referer
        self.bucket = bucket
        self.edges = edges
        self.http = http
        self.signals = signals
        self.stop_event = stop_event
        self.interval = max(0.0, float(interval or 0.0))
        self.host_limit = max(1, int(host_limit or 1))
        self.setAutoDelete(False)

    @Slot()
    def run(self) -> None:
        image: QImage | None = None
        network_used = False
        try:
            self.signals.started.emit(self.key)
        except RuntimeError:
            pass
        try:
            data = self._read_disk()
            if not data and not self.stop_event.is_set():
                network_used = True
                try:
                    fetched = self.http.get_bytes(
                        self.site_id,
                        self.url,
                        referer=self.referer,
                        # Slow image hosts (e.g. img.booru.org) serve 1-2 MB
                        # originals that can take >12 s under concurrency.
                        timeout=(6.0, 25.0),
                        retries=2,
                        # Image CDNs get their own cheap limiter; the site API
                        # limiter would serialise the grid at ~1 request/s.
                        limiter_key=f"img:{url_host(self.url)}",
                        limiter_interval=self.interval,
                        host_limit=self.host_limit,
                        cancel_event=self.stop_event,
                    )
                except Exception as exc:
                    log.debug("thumbnail fetch failed %s: %s", self.url, exc)
                else:
                    if _looks_like_image(fetched):
                        data = fetched
                        self._write_disk(data)
            if data and not self.stop_event.is_set():
                decoded = _decode_image_data(data)
                if not decoded.isNull():
                    # An in-flight download may be upgraded while it runs (the
                    # user switched to fewer columns); decode at the largest
                    # requested edge so the network bytes are only fetched once.
                    bucket = self.bucket
                    if self.edges is not None:
                        bucket = max(bucket, self.edges.get(self.key, 0))
                    image = _scale_for_bucket(decoded, bucket)
                else:
                    log.debug("thumbnail decode failed: %s", self.url)
        except Exception:
            log.debug("thumbnail task crashed: %s", self.url, exc_info=True)
        finally:
            try:
                self.signals.loaded.emit(self.key, image)
            except RuntimeError:
                pass
            try:
                self.signals.finished.emit(self.key, image is not None, network_used)
            except RuntimeError:
                pass

    def _disk_path(self) -> Path:
        digest = hashlib.sha1(self.key.encode("utf-8")).hexdigest()
        return GALLERY_THUMB_DIR / digest[:2] / f"{digest}.img"

    def _read_disk(self) -> bytes:
        try:
            path = self._disk_path()
            if path.exists() and path.stat().st_size > 256:
                data = path.read_bytes()
                if _looks_like_image(data):
                    return data
        except Exception:
            pass
        return b""

    def _write_disk(self, data: bytes) -> None:
        try:
            ensure_dirs()
            path = self._disk_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_bytes(data)
            temporary.replace(path)
        except Exception:
            pass


class ThumbnailLoader(QObject):
    """Shared thumbnail cache for gallery cards and the viewer."""

    batch_finished = Signal(object)

    _instance: "ThumbnailLoader | None" = None

    def __init__(self, http: HttpClient, settings) -> None:
        super().__init__()
        self._http = http
        self._settings = settings
        self._threads = _clamp_int(
            settings.get("gallery_thumb_threads", DEFAULT_THREADS), 2, 32, DEFAULT_THREADS
        )
        try:
            interval = float(
                settings.get("gallery_thumb_interval", DEFAULT_INTERVAL)
            )
        except Exception:
            interval = DEFAULT_INTERVAL
        self._interval = max(0.0, min(0.5, interval))
        self._host_limit = _clamp_int(
            settings.get("gallery_thumb_host_limit", DEFAULT_HOST_LIMIT),
            1,
            16,
            DEFAULT_HOST_LIMIT,
        )
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(self._threads)
        # Keep worker threads (and their thread-local requests sessions, thus
        # keep-alive connections and route memory) alive across scroll pauses.
        self._pool.setExpiryTimeout(60_000)
        self._signals = ThumbnailSignals()
        self._signals.started.connect(self._on_started)
        self._signals.loaded.connect(self._on_loaded)
        self._signals.finished.connect(self._on_finished)
        self._tasks: dict[str, ThumbnailTask] = {}
        self._pending: dict[str, list[Callable[[QPixmap | None], None]]] = {}
        self._pixmaps: "OrderedDict[str, QPixmap]" = OrderedDict()
        self._memory_bytes = 0
        self._edges: dict[str, int] = {}
        self._delivered_edges: dict[str, int] = {}
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        # Batch measurement state -----------------------------------------
        self._batch_started_at: float | None = None
        self._batch_label = "缩略图"
        self._batch_requested = 0
        self._batch_done = 0
        self._batch_failed = 0
        self._batch_hits = 0
        self._batch_network = 0
        self._batch_expected = 0
        self._active = 0
        self._peak_active = 0
        self._last_batch: ThumbnailBatchStats | None = None
        ThumbnailLoader._instance = self
        ensure_dirs()

    @classmethod
    def instance(cls) -> "ThumbnailLoader | None":
        return cls._instance

    # -- public ----------------------------------------------------------
    def request(
        self,
        site_id: str,
        url: str,
        *,
        referer: str = "",
        bucket: int = 480,
        callback: Callable[[QPixmap | None], None] | None = None,
    ) -> None:
        url = (url or "").strip()
        if not url:
            if callback:
                callback(None)
            return
        bucket = _clamp_int(bucket, MIN_EDGE, MAX_EDGE, 480)
        if self._stop_event.is_set():
            if callback:
                callback(None)
            return

        key = url
        cached: QPixmap | None = None
        task: ThumbnailTask | None = None
        stats: ThumbnailBatchStats | None = None
        cache_ready = False
        with self._lock:
            cached = self._pixmaps.get(key)
            cached_edge = (
                max(cached.width(), cached.height()) if cached is not None else 0
            )
            need_upgrade = cached is not None and bucket > cached_edge * UPGRADE_FACTOR
            if cached is not None and not need_upgrade:
                self._pixmaps.move_to_end(key)
                cache_ready = True
                if self._batch_started_at is not None:
                    self._batch_hits += 1
                    stats = self._finalize_batch_locked()
            else:
                # Callbacks are keyed by URL, so the viewer and a card that ask
                # for the same image at different sizes share one download.
                wanted = max(
                    self._edges.get(key, 0),
                    self._delivered_edges.get(key, 0),
                    bucket,
                )
                self._edges[key] = wanted
                if callback:
                    self._pending.setdefault(key, []).append(callback)
                if key not in self._tasks:
                    task = ThumbnailTask(
                        key,
                        site_id,
                        url,
                        referer,
                        wanted,
                        self._http,
                        self._signals,
                        self._stop_event,
                        edges=self._edges,
                        interval=self._interval,
                        host_limit=self._host_limit,
                    )
                    self._tasks[key] = task

        if cached is not None:
            if cache_ready:
                self._emit_batch(stats)
            # While a higher-resolution pass runs, show what we already have
            # immediately and deliver the sharper pixmap via the pending list.
            if callback:
                try:
                    callback(cached)
                except RuntimeError:
                    pass
            if cache_ready:
                return
        if task is None:
            # An identical URL is already in flight; its callback list covers us.
            return
        self._note_request()
        self._pool.start(task)

    def start_measurement(self, label: str = "缩略图", expected: int = 0) -> None:
        """Reset batch counters so the next burst is timed from now.

        ``expected`` makes cache hits count toward completion as well, which
        lets a benchmark wait for exactly N images even when some/all are
        already in memory.
        """
        with self._lock:
            self._batch_started_at = time.monotonic()
            self._batch_label = str(label or "缩略图")
            self._batch_requested = 0
            self._batch_done = 0
            self._batch_failed = 0
            self._batch_hits = 0
            self._batch_network = 0
            self._batch_expected = max(0, int(expected or 0))
            self._active = 0
            self._peak_active = 0

    @property
    def last_batch(self) -> ThumbnailBatchStats | None:
        return self._last_batch

    def stats(self) -> dict:
        batch = self._last_batch
        if batch is None:
            return {}
        return {
            "label": batch.label,
            "total": batch.total,
            "requested": batch.requested,
            "completed": batch.completed,
            "failed": batch.failed,
            "cache_hits": batch.cache_hits,
            "network": batch.network,
            "elapsed": round(batch.elapsed, 3),
            "threads": batch.threads,
            "host_limit": batch.host_limit,
            "peak_concurrency": batch.peak_concurrency,
        }

    def clear_memory(self) -> None:
        with self._lock:
            self._pixmaps.clear()
            self._memory_bytes = 0
            self._edges.clear()
            self._delivered_edges.clear()

    def set_threads(self, threads: int) -> None:
        """Apply a new pool size from the settings page without a restart."""
        count = _clamp_int(threads, 2, 32, self._threads)
        if count == self._threads:
            return
        self._threads = count
        self._pool.setMaxThreadCount(count)

    def trim_disk(self, max_mb: int | None = None) -> None:
        if max_mb is None:
            try:
                max_mb = int(self._settings.get("gallery_thumb_cache_mb", MAX_DISK_MB) or MAX_DISK_MB)
            except Exception:
                max_mb = MAX_DISK_MB
        limit = max(32, int(max_mb)) * 1024 * 1024
        try:
            files = sorted(
                (path for path in GALLERY_THUMB_DIR.rglob("*.img") if path.is_file()),
                key=lambda path: path.stat().st_mtime,
            )
            total = sum(path.stat().st_size for path in files)
            while files and total > limit:
                path = files.pop(0)
                try:
                    total -= path.stat().st_size
                    path.unlink()
                except Exception:
                    pass
        except Exception:
            pass

    def shutdown(self) -> None:
        self._stop_event.set()
        self._pool.clear()
        self._pool.waitForDone(1500)
        self.trim_disk()

    # -- batch accounting -------------------------------------------------
    def _note_request(self) -> None:
        with self._lock:
            if self._batch_started_at is None:
                self._batch_started_at = time.monotonic()
                self._batch_label = self._batch_label or "缩略图"
            self._batch_requested += 1

    @Slot(str)
    def _on_started(self, _key: str) -> None:
        """A worker thread actually began decoding/fetching this image."""
        with self._lock:
            self._active += 1
            self._peak_active = max(self._peak_active, self._active)

    def _finalize_batch_locked(self) -> ThumbnailBatchStats | None:
        if self._batch_started_at is None:
            return None
        if self._batch_expected > 0:
            # Explicit measurement (benchmark / 20-image batch): cache hits
            # count toward the expected total too.
            if self._batch_done + self._batch_hits < self._batch_expected:
                return None
        else:
            if self._batch_requested <= 0 or self._batch_done < self._batch_requested:
                return None
        elapsed = max(0.0, time.monotonic() - self._batch_started_at)
        stats = ThumbnailBatchStats(
            label=self._batch_label,
            requested=self._batch_requested,
            completed=self._batch_done,
            failed=self._batch_failed,
            cache_hits=self._batch_hits,
            network=self._batch_network,
            elapsed=elapsed,
            threads=self._threads,
            peak_concurrency=self._peak_active,
            host_limit=self._host_limit,
        )
        self._last_batch = stats
        self._batch_started_at = None
        self._batch_label = "缩略图"
        self._batch_requested = 0
        self._batch_done = 0
        self._batch_failed = 0
        self._batch_hits = 0
        self._batch_network = 0
        self._batch_expected = 0
        self._active = 0
        self._peak_active = 0
        return stats

    def _emit_batch(self, stats: ThumbnailBatchStats | None) -> None:
        if stats is None:
            return
        log.info(
            "thumbnail batch: %d images in %.2fs (network %d, failed %d, "
            "hits %d, peak %d/%d)",
            stats.total,
            stats.elapsed,
            stats.network,
            stats.failed,
            stats.cache_hits,
            stats.peak_concurrency,
            stats.threads,
        )
        try:
            self.batch_finished.emit(stats)
        except RuntimeError:
            pass

    # -- slots -----------------------------------------------------------
    @Slot(str, bool, bool)
    def _on_finished(self, key: str, ok: bool, network_used: bool = False) -> None:
        stats: ThumbnailBatchStats | None = None
        with self._lock:
            self._tasks.pop(key, None)
            self._edges.pop(key, None)
            self._active = max(0, self._active - 1)
            if self._batch_started_at is not None:
                self._batch_done += 1
                if not ok:
                    self._batch_failed += 1
                if network_used:
                    self._batch_network += 1
                stats = self._finalize_batch_locked()
        self._emit_batch(stats)

    @Slot(str, object)
    def _on_loaded(self, key: str, image) -> None:
        pixmap: QPixmap | None = None
        if isinstance(image, QImage) and not image.isNull():
            pixmap = QPixmap.fromImage(image)
        with self._lock:
            if pixmap is not None and not pixmap.isNull():
                previous = self._pixmaps.get(key)
                if previous is not None:
                    self._memory_bytes = max(
                        0, self._memory_bytes - _pixmap_bytes(previous)
                    )
                self._pixmaps[key] = pixmap
                self._pixmaps.move_to_end(key)
                self._memory_bytes += _pixmap_bytes(pixmap)
                self._delivered_edges[key] = max(
                    self._delivered_edges.get(key, 0),
                    max(pixmap.width(), pixmap.height()),
                )
                while self._pixmaps and self._memory_bytes > MAX_MEMORY_BYTES:
                    dropped_key, dropped = self._pixmaps.popitem(last=False)
                    self._memory_bytes = max(
                        0, self._memory_bytes - _pixmap_bytes(dropped)
                    )
                    self._delivered_edges.pop(dropped_key, None)
            callbacks = self._pending.pop(key, [])
        for callback in callbacks:
            try:
                callback(pixmap)
            except RuntimeError:
                continue
            except Exception:
                log.debug("thumbnail callback failed", exc_info=True)
