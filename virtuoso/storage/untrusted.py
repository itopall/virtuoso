"""Reading files from a directory an agent can write (a task worktree, a
project directory an agent ran in).

The one reader for such files. The directory chosen by Virtuoso (``root``)
is trusted; everything below it is not. Each component under ``root`` is
opened through a directory file descriptor without following a symlink; the
last one is checked with lstat (a non-regular entry, a FIFO included, is
never opened), opened ``O_NOFOLLOW|O_NONBLOCK`` and compared with that
lstat through fstat, so what is read is what was checked, with no path
lookup in between. Size limits apply to the bytes actually read. A failure
is a fixed code that carries no file content and no path.

Optional checks for channel files (a manifest an agent leaves for
Virtuoso): the expected owner and a single hard link.

Sources: agent-box ``untrusted_files.py`` (local branch, 77202c6/da87aa4)
merged with the p0c delegation manifest reader (storage/filesystem.py).
"""

import errno
import os
import stat
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Optional, Tuple, Union

UNTRUSTED_MISSING = "untrusted_file_missing"
UNTRUSTED_LINK = "untrusted_file_is_a_link"
UNTRUSTED_NOT_REGULAR = "untrusted_file_not_regular"
UNTRUSTED_TOO_LARGE = "untrusted_file_too_large"
UNTRUSTED_INVALID_PATH = "untrusted_file_invalid_path"
UNTRUSTED_UNREADABLE = "untrusted_file_unreadable"
UNTRUSTED_REPLACED = "untrusted_file_replaced"
UNTRUSTED_HARDLINK = "untrusted_file_hardlink"
UNTRUSTED_OWNER = "untrusted_file_owner"

_ROOT = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
_DIRECTORY = _ROOT | os.O_NOFOLLOW
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_CHUNK = 1024 * 1024

Relative = Union[str, PurePosixPath, Path]


class UntrustedFileError(OSError):
    """``code`` says why; str() is the code, never content or a path."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code

    def __str__(self) -> str:
        return self.code


def _parts(relative: Relative) -> Tuple[str, ...]:
    pure = PurePosixPath(os.fspath(relative))
    parts = pure.parts
    if not parts or pure.is_absolute() or any(part in ("", ".", "..") for part in parts):
        raise UntrustedFileError(UNTRUSTED_INVALID_PATH)
    return parts


def _translate(error: OSError) -> UntrustedFileError:
    if error.errno == errno.ENOENT:
        return UntrustedFileError(UNTRUSTED_MISSING)
    if error.errno in (errno.ELOOP, errno.ENOTDIR):
        return UntrustedFileError(UNTRUSTED_LINK)
    return UntrustedFileError(UNTRUSTED_UNREADABLE)


def _open_parent(root: Path, parts: Tuple[str, ...]) -> int:
    try:
        current = os.open(os.fspath(root), _ROOT)
    except OSError as error:
        raise _translate(error) from None
    for part in parts[:-1]:
        try:
            child = os.open(part, _DIRECTORY, dir_fd=current)
        except OSError as error:
            os.close(current)
            raise _translate(error) from None
        os.close(current)
        current = child
    return current


def open_untrusted(
    root: Path,
    relative: Relative,
    *,
    expected_uid: Optional[int] = None,
    single_link: bool = False,
) -> int:
    """A read-only descriptor of the regular file ``root/relative``, reached
    without following a symlink below ``root``; the caller closes it."""
    parts = _parts(relative)
    parent = _open_parent(Path(root), parts)
    try:
        try:
            before = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        except OSError as error:
            raise _translate(error) from None
        if stat.S_ISLNK(before.st_mode):
            raise UntrustedFileError(UNTRUSTED_LINK)
        if not stat.S_ISREG(before.st_mode):
            raise UntrustedFileError(UNTRUSTED_NOT_REGULAR)
        try:
            descriptor = os.open(parts[-1], _FILE, dir_fd=parent)
        except OSError as error:
            raise _translate(error) from None
    finally:
        os.close(parent)
    try:
        current = os.fstat(descriptor)
        if (current.st_dev, current.st_ino) != (before.st_dev, before.st_ino):
            raise UntrustedFileError(UNTRUSTED_REPLACED)
        if not stat.S_ISREG(current.st_mode):
            raise UntrustedFileError(UNTRUSTED_NOT_REGULAR)
        if single_link and current.st_nlink != 1:
            raise UntrustedFileError(UNTRUSTED_HARDLINK)
        if expected_uid is not None and current.st_uid != expected_uid:
            raise UntrustedFileError(UNTRUSTED_OWNER)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def open_untrusted_file(root: Path, relative: Relative) -> BinaryIO:
    """``open_untrusted`` as a binary file object."""
    return os.fdopen(open_untrusted(root, relative), "rb")


def read_descriptor(descriptor: int, max_bytes: int) -> bytes:
    """At most ``max_bytes`` from ``descriptor``; UNTRUSTED_TOO_LARGE when
    there is more (counted on what is read, not on st_size)."""
    if max_bytes < 0:
        raise ValueError("max_bytes must not be negative")
    chunks, total = [], 0
    while True:
        try:
            chunk = os.read(descriptor, min(_CHUNK, max_bytes + 1 - total))
        except OSError:
            raise UntrustedFileError(UNTRUSTED_UNREADABLE) from None
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > max_bytes:
            raise UntrustedFileError(UNTRUSTED_TOO_LARGE)
    return b"".join(chunks)


def read_untrusted(
    root: Path,
    relative: Relative,
    *,
    max_bytes: int,
    expected_uid: Optional[int] = None,
    single_link: bool = False,
) -> bytes:
    """The content of the regular file ``root/relative`` (at most
    ``max_bytes``), reached without following a symlink below ``root``."""
    descriptor = open_untrusted(
        root, relative, expected_uid=expected_uid, single_link=single_link
    )
    try:
        return read_descriptor(descriptor, max_bytes)
    finally:
        os.close(descriptor)


def read_untrusted_prefix(root: Path, relative: Relative, *, max_bytes: int) -> bytes:
    """Up to ``max_bytes + 1`` bytes of ``root/relative`` (so a caller can
    tell that there was more), without the size refusal."""
    descriptor = open_untrusted(root, relative)
    try:
        chunks, total = [], 0
        while total <= max_bytes:
            try:
                chunk = os.read(descriptor, min(_CHUNK, max_bytes + 1 - total))
            except OSError:
                raise UntrustedFileError(UNTRUSTED_UNREADABLE) from None
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        return b"".join(chunks)
    finally:
        os.close(descriptor)


__all__ = [
    "UNTRUSTED_HARDLINK", "UNTRUSTED_INVALID_PATH", "UNTRUSTED_LINK",
    "UNTRUSTED_MISSING", "UNTRUSTED_NOT_REGULAR", "UNTRUSTED_OWNER",
    "UNTRUSTED_REPLACED", "UNTRUSTED_TOO_LARGE", "UNTRUSTED_UNREADABLE",
    "UntrustedFileError", "open_untrusted", "open_untrusted_file",
    "read_descriptor", "read_untrusted", "read_untrusted_prefix",
]
