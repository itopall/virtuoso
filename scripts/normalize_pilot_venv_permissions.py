#!/usr/bin/env python3
"""Make a staged pilot venv service-group readable without following symlinks."""

from __future__ import annotations

import argparse
import grp
import os
import pwd
import stat
from pathlib import Path
from typing import Iterator


class VenvPermissionError(ValueError):
    pass


def _real_entries(root: Path) -> Iterator[Path]:
    """Yield root and contained non-symlink entries without following links."""
    yield root
    for directory, names, files in os.walk(root, topdown=True, followlinks=False):
        current = Path(directory)
        real_directories = []
        for name in names:
            path = current / name
            if path.is_symlink():
                continue
            real_directories.append(name)
            yield path
        names[:] = real_directories
        for name in files:
            path = current / name
            if not path.is_symlink():
                yield path


def normalize_venv_permissions(
    venv: Path,
    *,
    owner_uid: int,
    group_gid: int,
) -> dict:
    root = Path(venv)
    if root.is_symlink() or not root.is_dir():
        raise VenvPermissionError("venv must be a real directory")
    directories = 0
    files = 0
    executable_files = 0
    for path in _real_entries(root):
        metadata = path.lstat()
        if stat.S_ISDIR(metadata.st_mode):
            mode = 0o750
            directories += 1
        elif stat.S_ISREG(metadata.st_mode):
            executable = bool(stat.S_IMODE(metadata.st_mode) & 0o111)
            mode = 0o750 if executable else 0o640
            files += 1
            executable_files += int(executable)
        else:
            raise VenvPermissionError(
                f"unexpected non-file venv entry: {path}"
            )
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        if stat.S_ISDIR(metadata.st_mode):
            flags |= getattr(os, "O_DIRECTORY", 0)
        descriptor = os.open(path, flags)
        try:
            opened = os.fstat(descriptor)
            if (opened.st_dev, opened.st_ino) != (metadata.st_dev, metadata.st_ino):
                raise VenvPermissionError(f"venv entry changed during normalization: {path}")
            os.fchown(descriptor, owner_uid, group_gid)
            os.fchmod(descriptor, mode)
        finally:
            os.close(descriptor)
    return {
        "directories": directories,
        "files": files,
        "executable_files": executable_files,
        "symlinks_followed": False,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--venv", required=True, type=Path)
    parser.add_argument("--owner", default="root")
    parser.add_argument("--group", required=True)
    args = parser.parse_args(argv)
    try:
        owner_uid = pwd.getpwnam(args.owner).pw_uid
        group_gid = grp.getgrnam(args.group).gr_gid
        result = normalize_venv_permissions(
            args.venv, owner_uid=owner_uid, group_gid=group_gid
        )
    except KeyError as error:
        parser.error(f"unknown owner or group: {error}")
    except OSError as error:
        parser.error(f"venv permission normalization failed: {error}")
    print(
        "Normalized pilot venv permissions: "
        f"{result['directories']} directories, {result['files']} files, "
        f"{result['executable_files']} executable files; symlinks not followed."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
