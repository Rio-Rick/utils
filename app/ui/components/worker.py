"""Small bounded background-task helper for UI work other than queued media jobs."""

from __future__ import annotations

import itertools
import logging
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

log = logging.getLogger(__name__)


class TaskSignals(QObject):
    """Signals for one short background task."""

    finished = Signal(int, object, object)


class FunctionTask(QRunnable):
    """Run a callable away from the GUI thread and emit its value or exception."""

    def __init__(self, task_id: int, function: Callable[[], Any]) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self._task_id = task_id
        self._function = function
        self.signals = TaskSignals()

    def run(self) -> None:
        try:
            result = self._function()
        except Exception as exc:
            self.signals.finished.emit(self._task_id, None, exc)
        else:
            self.signals.finished.emit(self._task_id, result, None)


class BackgroundTasks(QObject):
    """An application-wide, bounded pool for preview, scan and dependency work."""

    def __init__(self, parent: QObject | None = None, *, threads: int = 2) -> None:
        super().__init__(parent)
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(max(1, threads))
        self.pool.setExpiryTimeout(10_000)
        self._ids = itertools.count(1)
        self._pending: dict[int, FunctionTask] = {}
        self._callbacks: dict[int, Callable[[Any, Exception | None], None]] = {}

    def submit(self, function: Callable[[], Any], callback: Callable[[Any, Exception | None], None]) -> FunctionTask:
        """Schedule ``function`` and deliver its result to ``callback`` on the GUI thread."""
        task_id = next(self._ids)
        task = FunctionTask(task_id, function)
        self._pending[task_id] = task
        self._callbacks[task_id] = callback
        task.signals.finished.connect(self._on_finished)
        self.pool.start(task)
        return task

    def _on_finished(self, task_id: int, result: Any, error: Exception | None) -> None:
        self._pending.pop(task_id, None)
        callback = self._callbacks.pop(task_id, None)
        if callback is not None:
            try:
                callback(result, error)
            except Exception:
                log.exception("A background-task result handler failed")
