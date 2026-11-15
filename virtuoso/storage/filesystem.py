"""Small, dependency-free atomic filesystem primitives."""

import json
import os
import shutil
import stat
import tempfile
from pathlib import Path
from typing import Any, Optional


def sync_directory(directory: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(str(directory), os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic_write_bytes(path: Path, content: bytes) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=str(destination.parent)
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(temporary_path), str(destination))
        sync_directory(destination.parent)
    finally:
        temporary_path.unlink(missing_ok=True)


def atomic_write_text(path: Path, content: str) -> None:
    atomic_write_bytes(Path(path), content.encode("utf-8"))


def atomic_write_json(path: Path, payload: Any) -> None:
    content = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    atomic_write_text(Path(path), content)


def atomic_create_text(path: Path, content: str) -> bool:
    """Create a file atomically and return False when it already exists."""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=str(destination.parent)
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(str(temporary_path), str(destination))
        except FileExistsError:
            return False
        sync_directory(destination.parent)
        return True
    finally:
        temporary_path.unlink(missing_ok=True)


def atomic_create_json(path: Path, payload: Any) -> bool:
    content = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    return atomic_create_text(Path(path), content)


def atomic_copy_file(source: Path, destination: Path) -> bool:
    """Copy one regular file without following links or replacing a peer."""
    source = Path(source)
    destination = Path(destination)
    if source.is_symlink() or not source.is_file():
        raise ValueError(f"Atomic copy source must be a regular file: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=str(destination.parent)
    )
    temporary_path = Path(temporary_name)
    try:
        with source.open("rb") as reader, os.fdopen(descriptor, "wb") as writer:
            shutil.copyfileobj(reader, writer, length=1024 * 1024)
            writer.flush()
            os.fsync(writer.fileno())
        try:
            os.link(str(temporary_path), str(destination))
        except FileExistsError:
            return False
        sync_directory(destination.parent)
        return True
    finally:
        temporary_path.unlink(missing_ok=True)


class UnsafeChannelFile(ValueError):
    """An agent-written channel file failed an ownership or file-type check."""


def read_agent_channel_file(
    path: Path, *, max_bytes: int, expected_uid: int
) -> Optional[bytes]:
    """Read a small file an agent left in its workspace, without trusting it.

    Returns None when the file does not exist. Refuses symlinks, hardlinks,
    non-regular files, a foreign owner and oversized content. The size limit is
    enforced on the bytes actually read, so growing the file after the check
    does not help. The file is never opened if lstat shows it is not regular, so
    FIFOs and devices are not touched.
    """
    path = Path(path)
    try:
        before = os.lstat(path)
    except FileNotFoundError:
        return None
    if os.path.islink(path):
        raise UnsafeChannelFile("channel_file_symlink")
    if not stat.S_ISREG(before.st_mode):
        raise UnsafeChannelFile("channel_file_not_regular")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise UnsafeChannelFile("channel_file_unopenable") from error
    try:
        current = os.fstat(fd)
        if (current.st_dev, current.st_ino) != (before.st_dev, before.st_ino):
            raise UnsafeChannelFile("channel_file_replaced")
        if not stat.S_ISREG(current.st_mode):
            raise UnsafeChannelFile("channel_file_not_regular")
        if current.st_nlink != 1:
            raise UnsafeChannelFile("channel_file_hardlink")
        if current.st_uid != expected_uid:
            raise UnsafeChannelFile("channel_file_owner")
        chunks = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(remaining, 65536))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        content = b"".join(chunks)
        if len(content) > max_bytes:
            raise UnsafeChannelFile("channel_file_too_large")
        return content
    finally:
        os.close(fd)
