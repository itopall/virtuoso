"""Deterministic teardown for Qt widgets created in desktop tests (#92).

A test that only lets a top-level widget fall out of scope leaves its C++
object alive until Python's cyclic GC happens to run, possibly in the middle
of a later test. ``dispose_widget`` releases it at a known point instead:
pending background workers finish, their queued signals are delivered while
the widget still exists, and only then is the widget closed and deleted.
"""


# A result handler may start a follow-up worker (sessions → agents snapshot),
# so one wait/deliver pass is not enough. A bounded number of passes keeps a
# regression into an endless fetch loop visible instead of hanging the suite.
MAX_DRAIN_ROUNDS = 10


def drain_workers(wait_ms: int = 5000) -> None:
    """Wait for the global pool and deliver results until nothing new starts.

    Done means every ``AsyncWorker`` that ran has had its ``finished`` signal
    delivered on this thread (it leaves ``_active_workers`` then). An idle
    pool alone is not enough: a worker may start and finish inside one
    ``processEvents`` and still have its result queued. Workers that never
    ran (a test patched ``QThreadPool.start``) have nothing to deliver.
    """
    from PySide6.QtCore import QCoreApplication, QThreadPool

    from virtuoso.ui.desktop.worker import AsyncWorker

    pool = QThreadPool.globalInstance()
    for _ in range(MAX_DRAIN_ROUNDS):
        pool.waitForDone(wait_ms)
        QCoreApplication.processEvents()
        undelivered = [w for w in AsyncWorker._active_workers if w.started_running]
        if pool.activeThreadCount() == 0 and not undelivered:
            return
    raise AssertionError(
        f"Qt worker pool still busy after {MAX_DRAIN_ROUNDS} drain rounds: "
        "a result handler keeps starting new workers (#92)"
    )


def dispose_widget(widget, wait_ms: int = 5000) -> None:
    """Close and delete ``widget`` now, after draining the global thread pool."""
    # Imported here so that importing this module never pre-empts the
    # PySide6 availability check in env_guards.
    from PySide6.QtCore import QCoreApplication, QEvent

    drain_workers(wait_ms)
    widget.close()
    widget.deleteLater()
    # deleteLater() only runs from an event loop; flush the DeferredDelete
    # event explicitly so the C++ object is gone before the next test starts.
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
