"""Gallery download queue (original/sample/thumbnail files, ID-only names)."""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Qt, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices

from ..config import (
    GALLERY_HISTORY_FILE,
    default_gallery_download_dir,
    ensure_dirs,
)
from .errors import GalleryCancelled, GalleryError, SiteChallengeError
from .models import GalleryPost

log = logging.getLogger(__name__)

_ID_RE = re.compile(r"[^0-9A-Za-z_-]+")
_ALLOWED_EXTS = {
    "jpg",
    "png",
    "gif",
    "webp",
    "bmp",
    "avif",
    "webm",
    "mp4",
    "mov",
    "m4v",
}
VARIANTS = {
    "file": ("原文件", "file_url", ""),
    "sample": ("大图", "sample_url", "_sample"),
    "thumb": ("缩略图", "preview_url", "_thumb"),
}
STATUS_TEXT = {
    "queued": "排队中",
    "fetching": "解析地址",
    "downloading": "下载中",
    "completed": "已完成",
    "failed": "失败",
    "cancelled": "已取消",
    "skipped": "已跳过",
}


def safe_post_id(value: str) -> str:
    cleaned = _ID_RE.sub("", str(value or "")).strip("._-")
    return cleaned[:80] or "unknown"


def format_size(num: float) -> str:
    num = float(num or 0)
    if num <= 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    index = 0
    while num >= 1024 and index < len(units) - 1:
        num /= 1024
        index += 1
    return f"{int(num)} B" if index == 0 else f"{num:.1f} {units[index]}"


def variant_url(post: GalleryPost, variant: str = "file") -> str:
    variant = variant if variant in VARIANTS else "file"
    if variant == "thumb":
        return post.preview_url or post.sample_url or post.file_url
    if variant == "sample":
        return post.sample_url or post.file_url or post.preview_url
    return post.file_url or post.sample_url or post.preview_url


def _url_ext(url: str, fallback: str = "jpg") -> str:
    try:
        path = urlsplit(url or "").path
        ext = path.rsplit(".", 1)[-1].lower()
    except Exception:
        ext = ""
    if ext == "jpeg":
        ext = "jpg"
    fallback = (fallback or "jpg").lower().lstrip(".")
    if fallback == "jpeg":
        fallback = "jpg"
    if fallback not in _ALLOWED_EXTS:
        fallback = "jpg"
    return ext if ext in _ALLOWED_EXTS else fallback


@dataclass
class GalleryDownloadJob:
    id: str
    site: str
    post: GalleryPost
    target: Path
    status: str = "queued"
    message: str = "等待开始"
    bytes_done: int = 0
    bytes_total: int = 0
    error: str = ""
    variant: str = "file"
    created_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)

    @property
    def display_name(self) -> str:
        label = VARIANTS.get(self.variant, VARIANTS["file"])[0]
        return f"#{self.post.id} · {label}" if self.variant != "file" else f"#{self.post.id}"

    @property
    def status_text(self) -> str:
        return STATUS_TEXT.get(self.status, self.status)

    @property
    def filename(self) -> str:
        return self.target.name


class GalleryDownloadManager(QObject):
    job_added = Signal(object)
    job_updated = Signal(object)
    job_finished = Signal(object)
    stats_changed = Signal()
    notice = Signal(str, str)
    challenge = Signal(str, str, str)  # site_id, job_id, challenged URL
    task_done = Signal(object, str, str)

    def __init__(self, service, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.service = service
        self.settings = service.settings
        self.http = service.http
        self.pool = QThreadPool(self)
        self._apply_threads()
        self.jobs: dict[str, GalleryDownloadJob] = {}
        self.order: list[str] = []
        self._active: set[str] = set()
        self._tasks: dict[str, GalleryDownloadTask] = {}
        self._history: list[dict] = []
        self._history_by_path: dict[str, str] = {}
        self._history_lock = threading.RLock()
        self._load_history()
        self.task_done.connect(self._finish_task, Qt.QueuedConnection)

    # -- settings --------------------------------------------------------
    @property
    def overwrite(self) -> bool:
        return bool(self.settings.get("gallery_overwrite_existing", False))

    @property
    def group_by_site(self) -> bool:
        return bool(self.settings.get("gallery_group_by_site", True))

    @property
    def root(self) -> Path:
        raw = str(
            self.settings.get("gallery_download_dir")
            or default_gallery_download_dir()
        )
        path = Path(raw).expanduser()
        try:
            path.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        return path

    def _apply_threads(self) -> None:
        try:
            value = int(self.settings.get("gallery_download_threads", 3) or 3)
        except Exception:
            value = 3
        self.pool.setMaxThreadCount(max(1, min(6, value)))

    def set_threads(self, value: int) -> None:
        self.settings.set("gallery_download_threads", max(1, min(6, int(value))))
        self.pool.setMaxThreadCount(max(1, min(6, int(value))))

    # -- paths -----------------------------------------------------------
    def target_path(
        self, site: str, post: GalleryPost, variant: str = "file"
    ) -> Path:
        folder = self.root / site if self.group_by_site else self.root
        variant = variant if variant in VARIANTS else "file"
        url = variant_url(post, variant)
        fallback = (post.file_ext or "jpg").lower().lstrip(".") or "jpg"
        ext = _url_ext(url, fallback)
        suffix = VARIANTS[variant][2]
        return folder / f"{safe_post_id(post.id)}{suffix}.{ext}"

    @staticmethod
    def job_key(site: str, post_id: str, variant: str = "file") -> str:
        variant = variant if variant in VARIANTS else "file"
        return f"{site}:{safe_post_id(post_id)}:{variant}"

    # -- enqueue ---------------------------------------------------------
    def enqueue(
        self, site: str, posts: list[GalleryPost], variant: str = "file"
    ) -> tuple[list[GalleryDownloadJob], int]:
        if not posts:
            return [], 0
        variant = variant if variant in VARIANTS else "file"
        ensure_dirs()
        created: list[GalleryDownloadJob] = []
        skipped = 0
        cross_site = 0
        for post in posts:
            target = self.target_path(site, post, variant)
            key = self.job_key(site, post.id, variant)
            if key in self._active:
                skipped += 1
                continue
            if target.exists() and target.stat().st_size > 0 and not self.overwrite:
                skipped += 1
                with self._history_lock:
                    owner = self._history_by_path.get(str(target).lower(), "")
                if owner and owner != site:
                    cross_site += 1
                continue
            job = GalleryDownloadJob(
                id=uuid.uuid4().hex,
                site=site,
                post=post,
                target=target,
                variant=variant,
            )
            self._active.add(key)
            self.jobs[job.id] = job
            self.order.insert(0, job.id)
            self.job_added.emit(job)
            task = GalleryDownloadTask(self, job)
            self._tasks[job.id] = task
            self.pool.start(task)
            created.append(job)
        if created:
            self.stats_changed.emit()
        if skipped:
            hint = (
                "可在设置中改为覆盖"
                if self.group_by_site
                else "建议在设置中开启“按站点分文件夹”"
            )
            if cross_site:
                self.notice.emit(
                    f"{skipped} 张已存在（其中 {cross_site} 张同名文件来自其他站点），已跳过。{hint}",
                    "warning",
                )
            else:
                self.notice.emit(f"{skipped} 张文件已存在，已跳过（{hint}）", "info")
        return created, skipped

    # -- lifecycle -------------------------------------------------------
    def cancel(self, job_id: str) -> None:
        job = self.jobs.get(job_id)
        if job is None or job.status in ("completed", "failed", "cancelled", "skipped"):
            return
        job.cancel_event.set()
        job.message = "正在取消…"
        self.job_updated.emit(job)

    def cancel_all(self) -> None:
        for job in list(self.jobs.values()):
            if job.status in ("queued", "fetching", "downloading"):
                job.cancel_event.set()
                job.message = "正在取消…"
                self.job_updated.emit(job)

    def retry(self, job_id: str) -> None:
        job = self.jobs.get(job_id)
        if job is None or job.status not in ("failed", "cancelled"):
            return
        key = self.job_key(job.site, job.post.id, job.variant)
        if key in self._active:
            return
        job.cancel_event = threading.Event()
        job.status = "queued"
        job.message = "等待重试"
        job.error = ""
        job.bytes_done = 0
        job.bytes_total = 0
        job.finished_at = 0.0
        self._active.add(key)
        self.job_updated.emit(job)
        self.stats_changed.emit()
        task = GalleryDownloadTask(self, job)
        self._tasks[job.id] = task
        self.pool.start(task)

    def clear_finished(self) -> None:
        for job_id in list(self.order):
            job = self.jobs.get(job_id)
            if job is not None and job.status in (
                "completed",
                "failed",
                "cancelled",
                "skipped",
            ):
                self.jobs.pop(job_id, None)
                self.order.remove(job_id)
        self.stats_changed.emit()

    def open_job(self, job_id: str) -> None:
        job = self.jobs.get(job_id)
        if job is None:
            return
        folder = job.target.parent
        if not folder.exists():
            folder = self.root
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def stats(self) -> dict:
        active = sum(
            1
            for job in self.jobs.values()
            if job.status in ("queued", "fetching", "downloading")
        )
        completed = sum(1 for job in self.jobs.values() if job.status == "completed")
        failed = sum(1 for job in self.jobs.values() if job.status == "failed")
        skipped = sum(1 for job in self.jobs.values() if job.status == "skipped")
        total_bytes = sum(
            job.bytes_done
            for job in self.jobs.values()
            if job.status in ("completed", "skipped")
        )
        return {
            "active": active,
            "completed": completed,
            "failed": failed,
            "skipped": skipped,
            "bytes": total_bytes,
        }

    @Slot(object, str, str)
    def _finish_task(self, job: GalleryDownloadJob, status: str, error: str) -> None:
        job.status = status
        job.error = error
        job.finished_at = time.time()
        key = self.job_key(job.site, job.post.id, job.variant)
        self._active.discard(key)
        self._tasks.pop(job.id, None)
        self.job_finished.emit(job)
        self.stats_changed.emit()

    # -- history ---------------------------------------------------------
    def _load_history(self) -> None:
        try:
            if GALLERY_HISTORY_FILE.exists():
                data = json.loads(GALLERY_HISTORY_FILE.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    self._history = [item for item in data if isinstance(item, dict)][-500:]
        except Exception:
            self._history = []
        for item in self._history:
            path = str(item.get("path") or "")
            site = str(item.get("site") or "")
            if path and site:
                self._history_by_path[path.lower()] = site
    def _record_history(self, job: GalleryDownloadJob) -> None:
        entry = {
            "site": job.site,
            "id": job.post.id,
            "path": str(job.target),
            "size": job.bytes_done,
            "variant": job.variant,
            "finished_at": int(time.time()),
        }
        with self._history_lock:
            self._history.append(entry)
            self._history = self._history[-500:]
            self._history_by_path[str(job.target).lower()] = job.site
            snapshot = list(self._history)
        try:
            ensure_dirs()
            temporary = GALLERY_HISTORY_FILE.with_suffix(".tmp")
            temporary.write_text(
                json.dumps(snapshot, ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
            temporary.replace(GALLERY_HISTORY_FILE)
        except Exception:
            log.debug("gallery download history save failed", exc_info=True)

    # -- shutdown --------------------------------------------------------
    def shutdown(self) -> None:
        self.cancel_all()
        try:
            self.pool.clear()
            self.pool.waitForDone(2000)
        except Exception:
            pass


class GalleryDownloadTask(QRunnable):
    def __init__(self, manager: GalleryDownloadManager, job: GalleryDownloadJob) -> None:
        super().__init__()
        self.manager = manager
        self.job = job
        self.setAutoDelete(False)

    @Slot()
    def run(self) -> None:
        job = self.job
        try:
            self._check_cancel()
            label = VARIANTS.get(job.variant, VARIANTS["file"])[0]
            self._update("fetching", f"正在解析{label}地址…")
            adapter = self.manager.service.adapter(job.site)
            post = job.post
            needs_detail = adapter.capabilities.detail and (
                (job.variant == "file" and not post.file_url)
                or (job.variant == "sample" and not post.sample_url)
                or (job.variant == "thumb" and not post.preview_url)
            )
            if needs_detail:
                try:
                    post = adapter.detail(post)
                except Exception:
                    post = job.post
            url = variant_url(post, job.variant)
            if not url:
                raise RuntimeError(f"没有可用的{label}地址")
            target = self.manager.target_path(job.site, post, job.variant)
            job.target = target
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() and target.stat().st_size > 0 and not self.manager.overwrite:
                job.bytes_done = target.stat().st_size
                job.bytes_total = job.bytes_done
                self._update("skipped", "文件已存在，已跳过")
                return
            self._check_cancel()
            self._update("downloading", "开始下载…")

            def progress(done: int, total: int) -> None:
                job.bytes_done = int(done)
                if total:
                    job.bytes_total = int(total)
                job.message = f"{format_size(done)}"
                self.manager.job_updated.emit(job)

            self.manager.http.download_to(
                job.site,
                url,
                target,
                referer=adapter.referer,
                cancel_event=job.cancel_event,
                progress=progress,
                timeout=(8.0, 60.0),
                retries=2,
            )
            job.bytes_done = target.stat().st_size if target.exists() else job.bytes_done
            job.bytes_total = job.bytes_done
            self.manager._record_history(job)
            self._update("completed", "下载完成")
        except GalleryCancelled:
            self._update("cancelled", "已取消")
        except SiteChallengeError as exc:
            self._update("failed", str(exc), error=str(exc))
            try:
                self.manager.challenge.emit(job.site, job.id, exc.url)
            except Exception:
                pass
        except GalleryError as exc:
            self._update("failed", str(exc), error=str(exc))
        except Exception as exc:
            log.debug("gallery download failed", exc_info=True)
            message = str(exc).strip() or type(exc).__name__
            if len(message) > 200:
                message = message[:199] + "…"
            self._update("failed", message, error=message)
        finally:
            self.manager.task_done.emit(self.job, self.job.status, self.job.error)

    def _update(self, status: str, message: str, *, error: str = "") -> None:
        self.job.status = status
        self.job.message = message
        if error:
            self.job.error = error
        if status in ("completed", "skipped"):
            self.job.bytes_total = self.job.bytes_total or self.job.bytes_done
        self.manager.job_updated.emit(self.job)

    def _check_cancel(self) -> None:
        if self.job.cancel_event.is_set():
            raise GalleryCancelled()
