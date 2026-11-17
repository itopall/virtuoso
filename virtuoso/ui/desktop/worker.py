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

    _active_workers = set()

    def __init__(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        super().__init__()
        self.fn = fn
        self.args = args
        self.kwargs = kwargs
        self.signals = WorkerSignals()
        self.setAutoDelete(True)

        # Retain reference to prevent premature Python GC before thread completion
        AsyncWorker._active_workers.add(self)
        self.signals.finished.connect(lambda: AsyncWorker._active_workers.discard(self))

    @Slot()
    def run(self) -> None:
        """Run the provided function in worker thread."""
        try:
            self.signals.started.emit()
            res = self.fn(*self.args, **self.kwargs)
            self.signals.result.emit(res)
        except Exception as exc:
            trace = traceback.format_exc()
            try:
                self.signals.error.emit(str(exc), trace)
            except RuntimeError:
                pass
        except RuntimeError:
            pass
        finally:
            try:
                self.signals.finished.emit()
            except RuntimeError:
                pass
            self.fn = None
            self.args = ()
            self.kwargs = {}
