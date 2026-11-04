"""Background asynchronous worker for Virtuoso Desktop using PySide6 QRunnable."""

import sys
import traceback
from typing import Any, Callable, Optional
from PySide6.QtCore import QObject, QRunnable, Signal, Slot


class WorkerSignals(QObject):
    """Signals available from a running worker thread."""
    started = Signal()
    finished = Signal()
    error = Signal(str, str)  # (error_message, traceback_str)
    result = Signal(object)


class AsyncWorker(QRunnable):
    """Worker thread for non-blocking backend network calls."""

    def __init__(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        super().__init__()
        self.fn = fn
        self.args = args
        self.kwargs = kwargs
        self.signals = WorkerSignals()
        self.setAutoDelete(True)

    @Slot()
    def run(self) -> None:
        """Run the provided function in worker thread."""
        self.signals.started.emit()
        try:
            res = self.fn(*self.args, **self.kwargs)
            self.signals.result.emit(res)
        except Exception as exc:
            trace = traceback.format_exc()
            self.signals.error.emit(str(exc), trace)
        finally:
            self.signals.finished.emit()
