"""Explicit guards for tests that depend on the host environment.

A test that needs something the host may lack (bubblewrap, PySide6, a
non-root user) says so with one of these guards instead of failing with an
unrelated error or silently doing nothing. Locally a missing dependency is a
visible *skip* with a reason. Where the dependency is mandatory (CI), the
matching ``VIRTUOSO_REQUIRE_*`` variable turns that skip into a *failure*, so
a broken runner can never pass by skipping:

* ``VIRTUOSO_REQUIRE_BWRAP=1``   bubblewrap must work
* ``VIRTUOSO_REQUIRE_PYSIDE6=1`` PySide6 must import
* ``VIRTUOSO_REQUIRE_SLIRP=1``   the agent box's slirp network must work

Running as root has no "require" switch: root is never a valid operator, so
the root-only skips stay skips everywhere.
"""

import functools
import os
import shutil
import subprocess
import unittest


REQUIRE_BWRAP = "VIRTUOSO_REQUIRE_BWRAP"
REQUIRE_PYSIDE6 = "VIRTUOSO_REQUIRE_PYSIDE6"
REQUIRE_SLIRP = "VIRTUOSO_REQUIRE_SLIRP"


class RequiredDependencyMissing(AssertionError):
    """A dependency marked as required by VIRTUOSO_REQUIRE_* is unavailable."""


def _required(variable):
    return os.environ.get(variable, "").strip() == "1"


@functools.lru_cache(maxsize=None)
def bwrap_status():
    """``(usable, reason)``: bwrap exists and can create an unprivileged box."""
    executable = shutil.which("bwrap")
    if not executable:
        return False, "bwrap is not installed"
    try:
        probe = subprocess.run(
            [executable, "--unshare-net", "--unshare-pid", "--unshare-ipc",
             "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
             "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
             "--proc", "/proc", "--dev", "/dev", "/bin/true"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, timeout=15, check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return False, f"bwrap probe failed: {error}"
    if probe.returncode != 0:
        detail = probe.stderr.decode("utf-8", "replace").strip().splitlines()[:1]
        return False, "bwrap cannot create a box: " + (detail[0] if detail else f"exit {probe.returncode}")
    return True, ""


@functools.lru_cache(maxsize=None)
def pyside6_status():
    try:
        import PySide6  # noqa: F401
        from PySide6 import QtWidgets  # noqa: F401
    except ImportError as error:
        return False, f"PySide6 is not importable: {error}"
    return True, ""


def _decision(status, variable):
    usable, reason = status
    if usable:
        return None
    if _required(variable):
        raise RequiredDependencyMissing(f"{variable}=1 but {reason}")
    return f"{reason} (set {variable}=1 to make this a failure)"


def require_bwrap(test_item=None):
    """Skip (or, with VIRTUOSO_REQUIRE_BWRAP=1, fail) when bwrap is unusable.

    Works as a class/method decorator and, called with no argument inside a
    test, as a statement: ``require_bwrap()``.
    """
    reason = _decision(bwrap_status(), REQUIRE_BWRAP)
    if test_item is None:
        if reason is not None:
            raise unittest.SkipTest(reason)
        return None
    if reason is None:
        return test_item
    return unittest.skip(reason)(test_item)


def bwrap_missing(detail):
    """For tests with their own bwrap probe: skip, or fail when required."""
    if _required(REQUIRE_BWRAP):
        raise RequiredDependencyMissing(f"{REQUIRE_BWRAP}=1 but {detail}")
    raise unittest.SkipTest(f"{detail} (set {REQUIRE_BWRAP}=1 to make this a failure)")


@functools.lru_cache(maxsize=None)
def slirp_status():
    """``(usable, reason)``: bwrap works and slirp4netns, nsenter and ip exist."""
    usable, reason = bwrap_status()
    if not usable:
        return False, reason
    for tool in ("slirp4netns", "nsenter", "ip"):
        if shutil.which(tool) is None:
            return False, f"{tool} is not installed"
    return True, ""


def require_slirp(test_item=None):
    """Skip (or, with VIRTUOSO_REQUIRE_SLIRP=1, fail) when the slirp network
    cannot be built. Class/method decorator, or a statement without argument."""
    reason = _decision(slirp_status(), REQUIRE_SLIRP)
    if test_item is None:
        if reason is not None:
            raise unittest.SkipTest(reason)
        return None
    if reason is None:
        return test_item
    return unittest.skip(reason)(test_item)


def require_pyside6_module():
    """Call at module import, before importing PySide6, in Qt test modules."""
    reason = _decision(pyside6_status(), REQUIRE_PYSIDE6)
    if reason is not None:
        raise unittest.SkipTest(reason)


def running_as_root():
    return hasattr(os, "geteuid") and os.geteuid() == 0


skip_if_root = unittest.skipIf(running_as_root(), "root is never an operator")
