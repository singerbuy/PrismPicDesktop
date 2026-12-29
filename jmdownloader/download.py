"""Download engine: chapter queue, image fetching, ZIP/PDF packaging."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Qt, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices

from .config import FORMATS, HISTORY_FILE, STATUS_TEXT, ensure_dirs
from .models import AlbumDetail, ChapterInfo
from .service import JMService
from .settings import Settings

log = logging.getLogger(__name__)

_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


class CancelledError(Exception):
    pass


def _safe_name(value: str, max_len: int = 96) -> str:
    clean = _ILLEGAL.sub("_", value or "").strip().strip(".")
    clean = re.sub(r"\s+", " ", clean)
    if not clean:
        clean = "未命名"
    if clean.upper().split(".")[0] in _RESERVED:
        clean = "_" + clean
    if len(clean) > max_len:
        clean = clean[:max_len].rstrip(" .")
    return clean or "未命名"


def _chapter_dirname(chapter: ChapterInfo) -> str:
    index = max(1, int(chapter.index or 1))
    name = _safe_name(chapter.name or "章节", 44)
    if len(name) > 48:
        name = name[:48].rstrip(" .")
    return f"第{index:03d}话 {name}"


def _album_dir(root: Path, album_id: str, album_title: str) -> Path:
    """Create an album folder named after the work, avoiding collisions."""
    root.mkdir(parents=True, exist_ok=True)
    base = _safe_name(album_title or f"JM {album_id}", 72)
    candidate = root / base
    meta_name = ".jm_album.json"
    with _dir_lock:
        # Look for a compatible existing folder.
        for folder in _album_candidates(root, base, album_id):
            meta = folder / meta_name
            if meta.exists():
                try:
                    info = json.loads(meta.read_text(encoding="utf-8"))
                    if str(info.get("id")) == str(album_id):
                        return folder
                except Exception:
                    pass
        # If the name is free, use it. Otherwise append the id.
        if not candidate.exists():
            candidate.mkdir(parents=True, exist_ok=True)
        else:
            candidate = root / f"{base} [{album_id}]"
            candidate.mkdir(parents=True, exist_ok=True)
        try:
            (candidate / meta_name).write_text(
                json.dumps(
                    {"id": str(album_id), "title": album_title},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception:
            pass
        return candidate


_dir_lock = threading.Lock()


def _album_candidates(root: Path, base: str, album_id: str) -> list[Path]:
    return [root / base, root / f"{base} [{album_id}]"]


def format_size(num: float) -> str:
    if num <= 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    index = 0
    while num >= 1024 and index < len(units) - 1:
        num /= 1024
        index += 1
    if index == 0:
        return f"{int(num)} B"
    return f"{num:.1f} {units[index]}"


def format_speed(num: float) -> str:
    return f"{format_size(num)}/s" if num > 0 else ""


@dataclass
class DownloadJob:
    id: str
    album_id: str
    album_title: str
    chapter: ChapterInfo
    fmt: str
    root: str
    status: str = "queued"
    progress: int = 0
    message: str = "等待开始"
    pages_total: int = 0
    pages_done: int = 0
    bytes: int = 0
    speed: float = 0.0
    output_path: str = ""
    error: str = ""
    created_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)

    @property
    def chapter_name(self) -> str:
        return self.chapter.label

    @property
    def status_text(self) -> str:
        return STATUS_TEXT.get(self.status, self.status)

    @property
    def format_name(self) -> str:
        return FORMATS.get(self.fmt, {}).get("short", self.fmt.upper())

    def history_dict(self) -> dict:
        return {
            "id": self.id,
            "album_id": self.album_id,
            "album_title": self.album_title,
            "chapter_index": self.chapter.index,
            "chapter_name": self.chapter.name,
            "chapter_label": self.chapter.label,
            "format": self.fmt,
            "output_path": self.output_path,
            "size": self.bytes,
            "finished_at": self.finished_at or time.time(),
            "status": self.status,
        }


class DownloadManager(QObject):
    job_added = Signal(object)
    job_updated = Signal(object)
    job_finished = Signal(object)
    stats_changed = Signal()
    notice = Signal(str, str)
    task_done = Signal(object, str, str, str)

    def __init__(self, service: JMService, settings: Settings, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.service = service
        self.settings = settings
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(max(1, int(settings.get("chapter_threads", 2))))
        self.jobs: dict[str, DownloadJob] = {}
        self.order: list[str] = []
        self.active_keys: set[str] = set()
        self._tasks: dict[str, ChapterTask] = {}
        self._opened_albums: set[str] = set()
        self.task_done.connect(self._finish_task, Qt.QueuedConnection)
        self.history: list[dict] = []
        self._load_history()

    # ------------------------------------------------------------------
    def _load_history(self) -> None:
        try:
            if HISTORY_FILE.exists():
                data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    self.history = data[-300:]
        except Exception:
            self.history = []

    def _save_history(self) -> None:
        try:
            ensure_dirs()
            HISTORY_FILE.write_text(
                json.dumps(self.history[-300:], ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
        except Exception:
            log.debug("history save failed", exc_info=True)

    # ------------------------------------------------------------------
    def set_chapter_threads(self, value: int) -> None:
        self.pool.setMaxThreadCount(max(1, min(8, int(value))))

    def enqueue(
        self,
        album_id: str,
        album_title: str,
        chapters: Iterable[ChapterInfo],
        *,
        fmt: str | None = None,
        notify: bool = True,
    ) -> int:
        fmt = fmt or self.settings.format
        root = str(self.settings.download_dir)
        added = 0
        for chapter in chapters:
            key = f"{chapter.photo_id}|{fmt}|{root}"
            if key in self.active_keys:
                continue
            job = DownloadJob(
                id=uuid.uuid4().hex,
                album_id=str(album_id),
                album_title=album_title or f"JM {album_id}",
                chapter=chapter,
                fmt=fmt,
                root=root,
            )
            self.active_keys.add(key)
            self.jobs[job.id] = job
            self.order.insert(0, job.id)
            self.job_added.emit(job)
            task = ChapterTask(self, job, key)
            self._tasks[job.id] = task
            self.pool.start(task)
            added += 1
        if added:
            self.stats_changed.emit()
            if notify:
                self.notice.emit(f"已加入 {added} 个章节到下载队列", "success")
        elif notify:
            self.notice.emit("所选章节已在下载队列中", "info")
        return added

    def enqueue_detail(self, detail: AlbumDetail, chapters: Iterable[ChapterInfo], *, notify: bool = True) -> int:
        return self.enqueue(detail.id, detail.title, chapters, notify=notify)

    def cancel(self, job_id: str) -> None:
        job = self.jobs.get(job_id)
        if not job:
            return
        if job.status in ("completed", "failed", "cancelled", "skipped"):
            return
        job.cancel_event.set()
        job.message = "正在取消…"
        self.job_updated.emit(job)

    def cancel_all(self) -> None:
        for job in list(self.jobs.values()):
            if job.status not in ("completed", "failed", "cancelled", "skipped"):
                job.cancel_event.set()
                job.message = "正在取消…"
                self.job_updated.emit(job)

    def retry(self, job_id: str) -> None:
        job = self.jobs.get(job_id)
        if not job or job.status not in ("failed", "cancelled"):
            return
        key = f"{job.chapter.photo_id}|{job.fmt}|{job.root}"
        if key in self.active_keys:
            return
        job.cancel_event = threading.Event()
        job.status = "queued"
        job.progress = 0
        job.error = ""
        job.message = "等待重试"
        job.bytes = 0
        job.speed = 0
        job.pages_done = 0
        job.pages_total = 0
        job.finished_at = 0
        self.active_keys.add(key)
        self.job_updated.emit(job)
        self.stats_changed.emit()
        task = ChapterTask(self, job, key)
        self._tasks[job.id] = task
        self.pool.start(task)

    def clear_finished(self) -> None:
        for job_id in list(self.order):
            job = self.jobs.get(job_id)
            if job and job.status in ("completed", "failed", "cancelled", "skipped"):
                self.jobs.pop(job_id, None)
                self.order.remove(job_id)
        self.stats_changed.emit()

    def _finish_task(self, job: DownloadJob, key: str, status: str, error: str = "") -> None:
        job.status = status
        job.error = error
        job.finished_at = time.time()
        job.speed = 0
        if status in ("completed", "skipped"):
            job.progress = 100
        self.active_keys.discard(key)
        self._tasks.pop(job.id, None)
        if status in ("completed", "skipped"):
            self.history.append(job.history_dict())
            self.history = self.history[-300:]
            self._save_history()
            if self.settings.get("open_after_download", False) and job.album_id not in self._opened_albums:
                self._opened_albums.add(job.album_id)
                target = Path(job.output_path)
                if target.is_file():
                    target = target.parent
                if target.exists():
                    QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))
        self.job_finished.emit(job)
        self.stats_changed.emit()

    def open_job(self, job_id: str) -> None:
        job = self.jobs.get(job_id)
        if job and job.output_path:
            path = Path(job.output_path)
            if path.is_file():
                path = path.parent
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path if path.exists() else Path(job.root))))

    def stats(self) -> dict:
        active = sum(1 for j in self.jobs.values() if j.status in ("queued", "fetching", "downloading", "packaging"))
        completed = sum(1 for j in self.jobs.values() if j.status == "completed")
        failed = sum(1 for j in self.jobs.values() if j.status == "failed")
        total_bytes = sum(j.bytes for j in self.jobs.values() if j.status in ("completed", "skipped"))
        return {
            "active": active,
            "completed": completed,
            "failed": failed,
            "bytes": total_bytes,
        }

    # ------------------------------------------------------------------
    @property
    def download_dir(self) -> Path:
        return self.settings.download_dir


class ChapterTask(QRunnable):
    def __init__(self, manager: DownloadManager, job: DownloadJob, key: str) -> None:
        super().__init__()
        self.manager = manager
        self.job = job
        self.key = key
        self.setAutoDelete(False)

    @Slot()
    def run(self) -> None:
        job = self.job
        try:
            self._check_cancel()
            self._update("fetching", 3, "正在获取章节信息…")
            client = self.manager.service.client()
            photo = self.manager.service.photo_detail(job.chapter.photo_id, fetch_album=False)
            pages = len(photo)
            if pages <= 0:
                raise RuntimeError("该章节没有可下载的图片")
            job.pages_total = pages
            self._check_cancel()

            album_dir = _album_dir(Path(job.root), job.album_id, job.album_title)
            chapter_dir = album_dir / _chapter_dirname(job.chapter)
            chapter_stem = _safe_name(
                f"第{max(1, job.chapter.index):03d}话 {job.chapter.name or '章节'}", 58
            )
            target = chapter_dir / f"{chapter_stem}.{job.fmt}"
            if job.fmt == "images":
                target = chapter_dir

            if self._already_done(chapter_dir, job.fmt, pages):
                job.output_path = str(target if job.fmt != "images" else chapter_dir)
                job.bytes = _dir_size(chapter_dir)
                job.pages_done = pages
                self._update("skipped", 100, "文件已存在，已跳过")
                return

            if job.fmt == "images":
                chapter_dir.mkdir(parents=True, exist_ok=True)
            else:
                chapter_dir.mkdir(parents=True, exist_ok=True)
            self._update("downloading", 5, f"0/{pages} 页")

            if job.fmt == "images":
                work_dir = chapter_dir
                keep_images = True
            else:
                work_dir = Path(job.root) / ".jm_tmp" / job.id
                if work_dir.exists():
                    shutil.rmtree(work_dir, ignore_errors=True)
                work_dir.mkdir(parents=True, exist_ok=True)
                keep_images = False

            images = self._download_images(client, photo, work_dir, pages)
            self._check_cancel()

            if job.fmt in ("zip", "pdf"):
                self._update("packaging", 88, "正在打包…")
                target.parent.mkdir(parents=True, exist_ok=True)
                tmp_target = target.with_name(target.name + ".part")
                try:
                    if job.fmt == "zip":
                        self._make_zip(images, tmp_target)
                    else:
                        self._make_pdf(images, tmp_target, work_dir)
                    if target.exists():
                        target.unlink()
                    tmp_target.replace(target)
                finally:
                    if tmp_target.exists():
                        try:
                            tmp_target.unlink()
                        except Exception:
                            pass
                job.output_path = str(target)
                job.bytes = target.stat().st_size if target.exists() else 0
                if work_dir.exists():
                    shutil.rmtree(work_dir, ignore_errors=True)
            else:
                job.output_path = str(chapter_dir)
                job.bytes = _dir_size(chapter_dir)
                self._write_marker(chapter_dir, job, pages)

            self._update("completed", 100, "下载完成")
        except CancelledError:
            self._cleanup_partial()
            self._update("cancelled", job.progress, "已取消")
        except Exception as exc:
            log.warning("download failed %s: %s", job.id, exc, exc_info=True)
            self._cleanup_partial()
            message = str(exc).strip() or type(exc).__name__
            if "不存在" in message or "Missing" in type(exc).__name__:
                message = "章节不存在，或需要登录 JM 后才能下载"
            if len(message) > 220:
                message = message[:220] + "…"
            self._update("failed", job.progress, "下载失败", error=message)
        finally:
            self.manager.task_done.emit(job, self.key, job.status, job.error)

    # ------------------------------------------------------------------
    def _update(self, status: str, progress: int, message: str, *, error: str = "") -> None:
        self.job.status = status
        self.job.progress = max(0, min(100, int(progress)))
        self.job.message = message
        if error:
            self.job.error = error
        self.manager.job_updated.emit(self.job)

    def _check_cancel(self) -> None:
        if self.job.cancel_event.is_set():
            raise CancelledError()

    def _already_done(self, chapter_dir: Path, fmt: str, pages: int) -> bool:
        if not self.manager.settings.get("skip_completed", True):
            return False
        if not chapter_dir.exists():
            return False
        if fmt == "images":
            marker = chapter_dir / ".jmdone"
            if not marker.exists():
                return False
            try:
                data = json.loads(marker.read_text(encoding="utf-8"))
                return int(data.get("pages", -1)) == int(pages)
            except Exception:
                return False
        suffix = ".zip" if fmt == "zip" else ".pdf"
        files = [p for p in chapter_dir.glob(f"*{suffix}") if p.is_file() and p.stat().st_size > 0]
        return bool(files)

    def _download_images(self, client, photo, work_dir: Path, pages: int) -> list[Path]:
        job = self.job
        image_items = list(photo)
        results: list[Path | None] = [None] * pages
        completed = 0
        total_bytes = 0
        started = time.time()
        last_update = 0.0
        lock = threading.Lock()

        # Existing images are reused when resuming image-mode downloads.
        for index, image in enumerate(image_items):
            path = work_dir / f"{index + 1:05d}{image.img_file_suffix or '.jpg'}"
            if path.exists() and path.stat().st_size > 100:
                results[index] = path
                total_bytes += path.stat().st_size
                completed += 1

        def fetch(index: int, image) -> tuple[int, Path, int]:
            path = work_dir / f"{index + 1:05d}{image.img_file_suffix or '.jpg'}"
            if path.exists() and path.stat().st_size > 100:
                return index, path, path.stat().st_size
            errors: list[Exception] = []
            for attempt in range(3):
                self._check_cancel()
                try:
                    tmp = path.with_name(f"{path.stem}.part{path.suffix}")
                    client.download_by_image_detail(image, str(tmp), decode_image=True)
                    if not tmp.exists() or tmp.stat().st_size < 80:
                        raise RuntimeError("图片数据为空")
                    if path.exists():
                        path.unlink()
                    tmp.replace(path)
                    return index, path, path.stat().st_size
                except CancelledError:
                    raise
                except Exception as exc:
                    errors.append(exc)
                    try:
                        if 'tmp' in locals() and tmp.exists():
                            tmp.unlink()
                    except Exception:
                        pass
                    time.sleep(0.8 + attempt * 0.6)
            raise RuntimeError(f"第 {index + 1} 页下载失败：{errors[-1] if errors else '未知错误'}")

        threads = max(1, min(8, int(self.manager.settings.get("image_threads", 4))))
        with ThreadPoolExecutor(max_workers=threads) as executor:
            futures = {
                executor.submit(fetch, index, image): index
                for index, image in enumerate(image_items)
                if results[index] is None
            }
            try:
                for future in as_completed(futures):
                    self._check_cancel()
                    try:
                        index, path, size = future.result()
                    except CancelledError:
                        for item in futures:
                            item.cancel()
                        raise
                    except Exception:
                        for item in futures:
                            item.cancel()
                        raise
                    with lock:
                        results[index] = path
                        completed += 1
                        total_bytes += size
                        job.pages_done = completed
                        job.bytes = total_bytes
                        now = time.time()
                        elapsed = max(0.001, now - started)
                        job.speed = total_bytes / elapsed
                        progress = 5 + int(80 * completed / max(1, pages))
                        if now - last_update > 0.18 or completed == pages:
                            last_update = now
                            self._update(
                                "downloading",
                                progress,
                                f"{completed}/{pages} 页 · {format_size(total_bytes)}",
                            )
            except Exception:
                for item in futures:
                    item.cancel()
                raise

        paths = [p for p in results if p is not None]
        if len(paths) != pages:
            raise RuntimeError("部分图片未能下载")
        return paths

    def _make_zip(self, images: list[Path], target: Path) -> None:
        with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            for index, path in enumerate(sorted(images), start=1):
                self._check_cancel()
                archive.write(path, arcname=path.name)
                self._update(
                    "packaging",
                    88 + int(10 * index / max(1, len(images))),
                    f"正在压缩 {index}/{len(images)}",
                )

    def _make_pdf(self, images: list[Path], target: Path, work_dir: Path) -> None:
        self._update("packaging", 90, "正在生成 PDF…")
        try:
            import img2pdf
        except Exception as exc:
            raise RuntimeError("缺少 PDF 组件 img2pdf，请重新安装程序") from exc
        pdf_inputs: list[str] = []
        converted_dir = work_dir / "_pdf"
        converted_dir.mkdir(exist_ok=True)
        for index, path in enumerate(sorted(images), start=1):
            if path.suffix.lower() in (".jpg", ".jpeg", ".png"):
                pdf_inputs.append(str(path))
            else:
                from PIL import Image

                with Image.open(path) as img:
                    if img.mode not in ("RGB", "L"):
                        img = img.convert("RGB")
                    out = converted_dir / f"{index:05d}.jpg"
                    img.save(out, "JPEG", quality=95, subsampling=1)
                    pdf_inputs.append(str(out))
            if index % 5 == 0:
                self._check_cancel()
                self._update("packaging", 90, f"正在准备 PDF {index}/{len(images)}")
        try:
            pdf_bytes = img2pdf.convert(pdf_inputs)
        except Exception:
            # Fallback that handles unusual color profiles.
            from PIL import Image

            pil_images = []
            for path in pdf_inputs:
                img = Image.open(path).convert("RGB")
                pil_images.append(img)
            if not pil_images:
                raise
            pil_images[0].save(
                target,
                "PDF",
                resolution=144.0,
                save_all=True,
                append_images=pil_images[1:],
            )
        else:
            target.write_bytes(pdf_bytes)
        self._check_cancel()
        self._update("packaging", 98, "PDF 已生成")

    def _write_marker(self, chapter_dir: Path, job: DownloadJob, pages: int) -> None:
        try:
            (chapter_dir / ".jmdone").write_text(
                json.dumps(
                    {
                        "id": job.chapter.photo_id,
                        "pages": pages,
                        "finished_at": int(time.time()),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except Exception:
            pass

    def _cleanup_partial(self) -> None:
        try:
            if self.job.fmt in ("zip", "pdf"):
                work = Path(self.job.root) / ".jm_tmp" / self.job.id
                if work.exists():
                    shutil.rmtree(work, ignore_errors=True)
        except Exception:
            pass


def _dir_size(path: Path) -> int:
    total = 0
    try:
        for entry in path.rglob("*"):
            if entry.is_file() and entry.name not in (".jmdone", ".jm_album.json"):
                total += entry.stat().st_size
    except Exception:
        pass
    return total
