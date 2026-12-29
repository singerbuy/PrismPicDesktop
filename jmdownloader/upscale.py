"""Local/real-time super-resolution backends.

Bundled runtimes:
- waifu2x-ncnn-vulkan (fast anime upscale)
- Real-ESRGAN ncnn-vulkan (RealESRGAN_x4plus, RealESRNet_x4plus,
  RealESRGAN_x4plus_anime_6B)

The reader shows the original image immediately and swaps in the enhanced
version when the background job finishes. Local files use the same runner but
can be written in place or to a separate copy.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Signal

from .config import CACHE_DIR, resource_path

log = logging.getLogger(__name__)

CREATE_NO_WINDOW = 0x08000000
MAX_CACHE_FILES = 24


def _valid_image_file(path: Path) -> bool:
    try:
        if not path.exists() or path.stat().st_size < 1024:
            return False
        from PIL import Image

        with Image.open(path) as image:
            image.verify()
        return True
    except Exception:
        return False


@dataclass(frozen=True)
class ModelSpec:
    key: str
    label: str
    backend: str
    backend_model: str
    scales: tuple[int, ...]
    note: str


MODEL_SPECS: dict[str, ModelSpec] = {
    "realesrgan_x4plus": ModelSpec(
        "realesrgan_x4plus",
        "RealESRGAN_x4plus",
        "realesrgan",
        "realesrgan-x4plus",
        (2, 3, 4),
        "通用模型，细节丰富",
    ),
    "realesrnet_x4plus": ModelSpec(
        "realesrnet_x4plus",
        "RealESRNet_x4plus",
        "realesrgan",
        "realesrnet-x4plus",
        (2, 3, 4),
        "更平滑，伪影更少",
    ),
    "realesrgan_x4plus_anime_6B": ModelSpec(
        "realesrgan_x4plus_anime_6B",
        "RealESRGAN_x4plus_anime_6B",
        "realesrgan",
        "realesrgan-x4plus-anime",
        (2, 3, 4),
        "动漫/漫画专用，速度快",
    ),
    "waifu2x": ModelSpec(
        "waifu2x",
        "waifu2x 快速",
        "waifu2x",
        "models-cunet",
        (2, 4),
        "轻量快速，适合边看边超分",
    ),
}

MODEL_ORDER = [
    "realesrgan_x4plus",
    "realesrnet_x4plus",
    "realesrgan_x4plus_anime_6B",
    "waifu2x",
]
DEFAULT_MODEL = "realesrgan_x4plus_anime_6B"


def model_label(key: str) -> str:
    spec = MODEL_SPECS.get(key)
    return spec.label if spec else key


@dataclass(frozen=True)
class UpscaleOptions:
    model: str = DEFAULT_MODEL
    scale: int = 2
    tile: int = 0
    tta: bool = False
    gpu: int = 0
    output_format: str = "jpg"

    @property
    def spec(self) -> ModelSpec:
        return MODEL_SPECS.get(self.model, MODEL_SPECS[DEFAULT_MODEL])

    @property
    def cache_key(self) -> str:
        return f"{self.model}_s{self.scale}_t{self.tile}_{1 if self.tta else 0}"

    @classmethod
    def from_online_settings(cls, settings) -> "UpscaleOptions":
        model = str(settings.get("online_sr_model", DEFAULT_MODEL))
        if model == "none" or model not in MODEL_SPECS:
            model = DEFAULT_MODEL
        spec = MODEL_SPECS[model]
        # Online reading defaults to the highest available scale (4×) and the
        # user can lower it to 2×/3× in Settings.
        highest = max(spec.scales)
        try:
            scale = int(settings.get("online_sr_scale", highest) or highest)
        except Exception:
            scale = highest
        if scale not in spec.scales:
            scale = highest
        return cls(
            model=model,
            scale=scale,
            tile=0,
            tta=False,
            output_format="jpg",
        )

    @classmethod
    def from_settings(cls, settings) -> "UpscaleOptions":
        model = str(settings.get("ai_model", DEFAULT_MODEL))
        spec = MODEL_SPECS.get(model, MODEL_SPECS[DEFAULT_MODEL])
        try:
            scale = int(settings.get("ai_scale", spec.scales[0]))
        except Exception:
            scale = spec.scales[0]
        if scale not in spec.scales:
            scale = spec.scales[0]
        try:
            tile = int(settings.get("ai_tile", 0))
        except Exception:
            tile = 0
        if tile not in (0, 128, 256, 512, 1024):
            tile = 0
        return cls(
            model=spec.key,
            scale=scale,
            tile=tile,
            tta=bool(settings.get("ai_tta", False)),
            output_format="jpg",
        )


class SuperResolutionRunner:
    """Runs one image through the bundled ncnn Vulkan executables."""

    def __init__(self) -> None:
        self.waifu_dir = resource_path("jmdownloader/vendor/waifu2x")
        self.realesrgan_dir = resource_path("jmdownloader/vendor/realesrgan")
        self.waifu_binary = self.waifu_dir / "waifu2x-ncnn-vulkan.exe"
        self.realesrgan_binary = self.realesrgan_dir / "realesrgan-ncnn-vulkan.exe"
        self.waifu_models = self.waifu_dir / "models-cunet"
        self.realesrgan_models = self.realesrgan_dir / "models"
        self._proc: subprocess.Popen | None = None
        self._proc_lock = threading.Lock()

    def available(self, model: str) -> bool:
        spec = MODEL_SPECS.get(model)
        if spec is None:
            return False
        if spec.backend == "waifu2x":
            return self.waifu_binary.exists() and (
                self.waifu_models / "noise2_scale2.0x_model.bin"
            ).exists()
        return (
            self.realesrgan_binary.exists()
            and (self.realesrgan_models / f"{spec.backend_model}.bin").exists()
            and (self.realesrgan_models / f"{spec.backend_model}.param").exists()
        )

    def command(self, source: Path, target: Path, options: UpscaleOptions) -> list[str]:
        spec = options.spec
        fmt = options.output_format if options.output_format in ("jpg", "png", "webp") else "jpg"
        if spec.backend == "waifu2x":
            command = [
                str(self.waifu_binary),
                "-i", str(source),
                "-o", str(target),
                "-s", str(options.scale),
                "-n", "2",
                "-g", str(options.gpu),
                "-m", str(self.waifu_models),
                "-f", fmt,
            ]
            if options.tile > 0:
                command += ["-t", str(options.tile)]
            if options.tta:
                command.append("-x")
            return command
        command = [
            str(self.realesrgan_binary),
            "-i", str(source),
            "-o", str(target),
            "-n", spec.backend_model,
            "-s", "4",
            "-g", str(options.gpu),
            "-m", str(self.realesrgan_models),
            "-f", fmt,
        ]
        if options.tile > 0:
            command += ["-t", str(options.tile)]
        if options.tta:
            command.append("-x")
        return command

    def _temp_dirs(self, vendor: Path) -> list[Path]:
        dirs = [
            vendor / ".upscale_tmp",
            CACHE_DIR / "upscale_tmp",
            Path(tempfile.gettempdir()) / "jm_upscale",
            Path.cwd() / ".upscale_tmp",
        ]
        unique: list[Path] = []
        seen: set[str] = set()
        for folder in dirs:
            key = str(folder).lower()
            if key not in seen:
                seen.add(key)
                unique.append(folder)
        return unique

    @staticmethod
    def _resize_result(path: Path, scale: int, fmt: str) -> None:
        try:
            from PIL import Image

            with Image.open(path) as image:
                width = max(1, int(image.width * scale / 4))
                height = max(1, int(image.height * scale / 4))
                resized = image.resize((width, height), Image.Resampling.LANCZOS)
                if fmt == "jpg" and resized.mode not in ("RGB", "L"):
                    resized = resized.convert("RGB")
                resized.save(path, format={"jpg": "JPEG", "png": "PNG", "webp": "WEBP"}[fmt], quality=95)
        except Exception as exc:
            log.warning("post-resize failed: %s", exc)

    def _install(self, temporary: Path, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        staged = target.with_name(f".{target.stem}.{uuid.uuid4().hex}.tmp{target.suffix}")
        try:
            shutil.copyfile(temporary, staged)
            os.replace(staged, target)
        finally:
            try:
                if staged.exists():
                    staged.unlink()
            except Exception:
                pass

    def run(self, source: Path, target: Path, options: UpscaleOptions) -> None:
        source = Path(source)
        if not source.exists() or source.stat().st_size < 32:
            raise RuntimeError("超分源图不存在或为空，请重新加载原图")
        try:
            from PIL import Image

            with Image.open(source) as image:
                image.verify()
        except Exception as exc:
            raise RuntimeError(f"超分源图无法读取：{exc}") from exc
        spec = options.spec
        vendor = self.waifu_dir if spec.backend == "waifu2x" else self.realesrgan_dir
        last_error = ""
        fmt = options.output_format if options.output_format in ("jpg", "png", "webp") else "jpg"
        for temp_dir in self._temp_dirs(vendor):
            temporary = temp_dir / f"{uuid.uuid4().hex}.{fmt}"
            try:
                temp_dir.mkdir(parents=True, exist_ok=True)
                command = self.command(source, temporary, options)
                kwargs = {
                    "cwd": str(vendor),
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.PIPE,
                }
                if sys.platform == "win32":
                    kwargs["creationflags"] = CREATE_NO_WINDOW
                proc = subprocess.Popen(command, **kwargs)
                with self._proc_lock:
                    self._proc = proc
                try:
                    _stdout, stderr = proc.communicate(timeout=300)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate()
                    raise RuntimeError("超分处理超时")
                finally:
                    with self._proc_lock:
                        if self._proc is proc:
                            self._proc = None
                text = (stderr or b"").decode("utf-8", errors="replace")[-800:]
                if proc.returncode != 0 or not temporary.exists() or temporary.stat().st_size < 1024:
                    last_error = text or f"超分程序退出码 {proc.returncode}"
                    continue
                if not _valid_image_file(temporary):
                    last_error = "超分输出图片损坏"
                    continue
                if spec.backend == "realesrgan" and options.scale != 4:
                    self._resize_result(temporary, options.scale, fmt)
                self._install(temporary, target)
                return
            except Exception as exc:
                last_error = str(exc)
                log.warning("super resolution failed: %s", exc)
            finally:
                try:
                    if temporary.exists():
                        temporary.unlink()
                except Exception:
                    pass
        raise RuntimeError(last_error or "超分未能生成输出文件")

    def shutdown(self) -> None:
        with self._proc_lock:
            proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass


class UpscaleService(QObject):
    """Serialized background upscaling queue (reader pages and gallery files)."""

    page_ready = Signal(str, int, str)
    page_failed = Signal(str, int, str)
    file_ready = Signal(str, str)
    file_failed = Signal(str, str)
    unavailable = Signal(str)

    _instance: "UpscaleService | None" = None

    def __init__(self) -> None:
        super().__init__()
        self.runner = SuperResolutionRunner()
        self._queue: list[tuple[str, str, int, str, UpscaleOptions, bool]] = []
        self._file_queue: list[tuple[str, Path, Path, UpscaleOptions, bool]] = []
        self._requested: set[tuple[str, int, str]] = set()
        self._file_requested: set[str] = set()
        self._condition = threading.Condition()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False
        self._lock = threading.Lock()
        self._failures = 0

    @classmethod
    def instance(cls) -> "UpscaleService":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def available(self, options: UpscaleOptions | None = None) -> bool:
        return self.runner.available((options or UpscaleOptions()).model)

    def request(
        self,
        token: str,
        photo_id: str,
        index: int,
        source_path: str,
        options: UpscaleOptions | None = None,
        *,
        priority: bool = False,
    ) -> None:
        options = options or UpscaleOptions()
        if not source_path or not self.available(options):
            return
        key = (token, index, options.cache_key)
        target = self.cache_path(photo_id, index, options)
        with self._lock:
            if key in self._requested and target.exists():
                return
            self._requested.add(key)
        if target.exists() and _valid_image_file(target):
            QTimer.singleShot(0, lambda: self.page_ready.emit(token, index, str(target)))
            return
        item = (token, str(photo_id), int(index), str(source_path), options, priority)
        with self._condition:
            if priority:
                self._queue.insert(0, item)
            else:
                self._queue.append(item)
            self._condition.notify()
        self._ensure_thread()

    def cancel_token(self, token: str) -> None:
        with self._condition:
            self._queue = [item for item in self._queue if item[0] != token]
            self._condition.notify_all()
        with self._lock:
            self._requested = {key for key in self._requested if key[0] != token}

    # -- generic file jobs (gallery viewer) ------------------------------
    def request_file(
        self,
        request_id: str,
        source: Path,
        target: Path,
        options: UpscaleOptions | None = None,
        *,
        priority: bool = False,
    ) -> None:
        options = options or UpscaleOptions()
        source = Path(source)
        target = Path(target)
        if not request_id:
            return
        if not self.available(options):
            message = f"{options.spec.label} 超分模型不可用"
            QTimer.singleShot(0, lambda: self.file_failed.emit(request_id, message))
            return
        if target.exists():
            if _valid_image_file(target):
                QTimer.singleShot(
                    0, lambda: self.file_ready.emit(request_id, str(target))
                )
                return
            try:
                target.unlink()
            except Exception:
                pass
        with self._lock:
            if request_id in self._file_requested:
                return
            self._file_requested.add(request_id)
        item = (request_id, source, target, options, priority)
        with self._condition:
            if priority:
                self._file_queue.insert(0, item)
            else:
                self._file_queue.append(item)
            self._condition.notify()
        self._ensure_thread()

    def cancel_file(self, request_id: str) -> None:
        with self._condition:
            self._file_queue = [
                item for item in self._file_queue if item[0] != request_id
            ]
            self._condition.notify_all()
        with self._lock:
            self._file_requested.discard(request_id)

    def cache_path(self, photo_id: str, index: int, options: UpscaleOptions | None = None) -> Path:
        options = options or UpscaleOptions()
        return (
            CACHE_DIR
            / "reader"
            / str(photo_id)
            / "upscaled"
            / "v2"
            / options.cache_key
            / f"{index + 1:05d}.jpg"
        )

    def _ensure_thread(self) -> None:
        if (
            self._started
            and self._thread is not None
            and self._thread.is_alive()
            and not self._stop.is_set()
        ):
            return
        if self._stop.is_set():
            return
        self._started = True
        self._thread = threading.Thread(target=self._worker, name="jm-upscaler", daemon=True)
        self._thread.start()

    def _worker(self) -> None:
        while not self._stop.is_set():
            kind = ""
            item = None
            with self._condition:
                while (
                    not self._queue
                    and not self._file_queue
                    and not self._stop.is_set()
                ):
                    self._condition.wait(timeout=0.5)
                if self._stop.is_set():
                    return
                if self._file_queue:
                    kind = "file"
                    item = self._file_queue.pop(0)
                elif self._queue:
                    kind = "reader"
                    item = self._queue.pop(0)
            if item is None:
                continue

            if kind == "file":
                request_id, source, target, options, _priority = item
                last_error = ""
                try:
                    if target.exists() and _valid_image_file(target):
                        self.file_ready.emit(request_id, str(target))
                        continue
                    if target.exists():
                        try:
                            target.unlink()
                        except Exception:
                            pass
                    # One queue-level retry on top of the runner's per-runtime
                    # retries. Transient Vulkan/proxy/partial-file failures
                    # recover without asking the user to click again.
                    for attempt in range(2):
                        if self._stop.is_set():
                            raise RuntimeError("程序正在退出")
                        try:
                            self.runner.run(source, target, options)
                            if not _valid_image_file(target):
                                raise RuntimeError("超分结果损坏或为空")
                            self._trim_cache(target.parent)
                            self.file_ready.emit(request_id, str(target))
                            last_error = ""
                            break
                        except Exception as exc:
                            last_error = str(exc)
                            log.warning(
                                "gallery upscale failed for %s (attempt %s): %s",
                                request_id,
                                attempt + 1,
                                exc,
                            )
                            try:
                                if target.exists():
                                    target.unlink()
                            except Exception:
                                pass
                            if attempt == 0:
                                time.sleep(0.6)
                                continue
                            raise
                except Exception as exc:
                    message = str(exc) or "超分失败"
                    if "源图" in message or "不存在" in message:
                        message = f"{message}；请重新打开原图后再试"
                    self.file_failed.emit(request_id, message)
                finally:
                    with self._lock:
                        self._file_requested.discard(request_id)
                continue

            token, photo_id, index, source_path, options, _priority = item
            target = self.cache_path(photo_id, index, options)
            if target.exists() and _valid_image_file(target):
                self.page_ready.emit(token, index, str(target))
                continue
            try:
                self.runner.run(Path(source_path), target, options)
                self._trim_cache(target.parent)
                self.page_ready.emit(token, index, str(target))
                self._failures = 0
            except Exception as exc:
                log.warning("AI upscale failed for %s#%s: %s", photo_id, index, exc)
                self.page_failed.emit(token, index, str(exc))
                self._failures += 1
                if self._failures >= 2:
                    self.unavailable.emit(
                        f"{options.spec.label} 超分失败，已回退到原图显示：{exc}"
                    )
                    return

    @staticmethod
    def _trim_cache(folder: Path) -> None:
        try:
            files = sorted(
                (p for p in folder.glob("*.jpg") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
            )
            while len(files) > MAX_CACHE_FILES:
                oldest = files.pop(0)
                try:
                    oldest.unlink()
                except Exception:
                    pass
        except Exception:
            pass

    def shutdown(self) -> None:
        self._stop.set()
        with self._condition:
            self._queue.clear()
            self._file_queue.clear()
            self._condition.notify_all()
        with self._lock:
            self._file_requested.clear()
        self.runner.shutdown()
