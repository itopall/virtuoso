"""Deterministic teardown for Qt widgets created in desktop tests (#92).

A test that only lets a top-level widget fall out of scope leaves its C++
object alive until Python's cyclic GC happens to run, possibly in the middle
of a later test. ``dispose_widget`` releases it at a known point instead:
pending background workers finish, their queued signals are delivered while
the widget still exists, and only then is the widget closed and deleted.
"""



def dispose_widget(widget, wait_ms: int = 5000) -> None:
    """Close and delete ``widget`` now, after draining the global thread pool."""
    # Imported here so that importing this module never pre-empts the
    # PySide6 availability check in env_guards.
    from PySide6.QtCore import QCoreApplication, QEvent, QThreadPool

    QThreadPool.globalInstance().waitForDone(wait_ms)
    QCoreApplication.processEvents()
    widget.close()
    widget.deleteLater()
    # deleteLater() only runs from an event loop; flush the DeferredDelete
    # event explicitly so the C++ object is gone before the next test starts.
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
