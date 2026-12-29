"""Small QRunnable helpers used for all non-blocking UI work."""
from __future__ import annotations

import logging
import traceback
from typing import Any, Callable

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal, Slot

log = logging.getLogger(__name__)
_ACTIVE_WORKERS: set["FunctionWorker"] = set()


class WorkerSignals(QObject):
    result = Signal(object)
    error = Signal(str)
    finished = Signal()


class FunctionWorker(QRunnable):
    """Run a callable on a QThreadPool and report its result.

    The callable may accept a ``progress`` keyword.  When it does, a progress
    signal (percent, message) is exposed for callers that need it.
    """

    def __init__(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        super().__init__()
        self.fn = fn
        self.args = args
        self.kwargs = kwargs
        self.signals = WorkerSignals()
        self.setAutoDelete(False)

    @Slot()
    def run(self) -> None:
        try:
            result = self.fn(*self.args, **self.kwargs)
        except Exception as exc:
            log.debug("worker failed: %s", exc, exc_info=True)
            message = _friendly_error(exc)
            try:
                self.signals.error.emit(message)
            except RuntimeError:
                # The owning window/signal object was destroyed while the
                # worker was still running (e.g. the app is closing).
                return
        else:
            try:
                self.signals.result.emit(result)
            except RuntimeError:
                return
        finally:
            try:
                self.signals.finished.emit()
            except RuntimeError:
                pass


def run_async(
    fn: Callable[..., Any],
    *args: Any,
    on_result: Callable[[Any], None] | None = None,
    on_error: Callable[[str], None] | None = None,
    on_finished: Callable[[], None] | None = None,
    pool: QThreadPool | None = None,
    **kwargs: Any,
) -> FunctionWorker:
    worker = FunctionWorker(fn, *args, **kwargs)
    if on_result is not None:
        worker.signals.result.connect(on_result)
    if on_error is not None:
        worker.signals.error.connect(on_error)
    if on_finished is not None:
        worker.signals.finished.connect(on_finished)
    _ACTIVE_WORKERS.add(worker)
    worker.signals.finished.connect(lambda: _ACTIVE_WORKERS.discard(worker))
    (pool or QThreadPool.globalInstance()).start(worker)
    return worker


def _friendly_error(exc: Exception) -> str:
    text = str(exc).strip()
    name = type(exc).__name__
    if isinstance(exc, (TimeoutError,)):
        return "网络请求超时，请检查网络或代理设置"
    if "Connection" in name or "Connect" in text or "Failed to connect" in text:
        return "无法连接 JM 服务器，请检查网络或稍后重试"
    if "Missing" in name:
        return "作品不存在，或需要登录后才能访问"
    if "JSON" in name or "json" in text.lower():
        return "服务器返回异常数据，请稍后重试"
    if not text:
        return f"请求失败（{name}）"
    return text if len(text) <= 240 else text[:240] + "…"


def format_exception() -> str:
    return traceback.format_exc()
