#!/usr/bin/env python3
"""Rewrite generated venv bin text paths before an atomic prefix commit."""

import argparse
from pathlib import Path


def relocate(venv: Path, from_prefix: Path, to_prefix: Path) -> int:
    source = str(Path(from_prefix)).encode()
    target = str(Path(to_prefix)).encode()
    changed = 0
    bin_root = Path(venv) / "bin"
    for path in bin_root.iterdir():
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 1024 * 1024:
            continue
        content = path.read_bytes()
        if b"\x00" in content[:4096] or source not in content:
            continue
        path.write_bytes(content.replace(source, target))
        changed += 1
    return changed


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--venv", required=True, type=Path)
    parser.add_argument("--from-prefix", required=True, type=Path)
    parser.add_argument("--to-prefix", required=True, type=Path)
    args = parser.parse_args(argv)
    if not args.venv.is_dir() or args.from_prefix == args.to_prefix:
        parser.error("venv must exist and source/destination prefixes must differ")
    relocate(args.venv, args.from_prefix, args.to_prefix)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
