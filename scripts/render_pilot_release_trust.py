#!/usr/bin/env python3
"""Render a reviewable trust record for the privileged pilot launcher."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path


REVISION_RE = re.compile(r"[0-9a-f]{40}")


def run_git(source: Path, *arguments: str, binary: bool = False):
    return subprocess.run(
        [
            "/usr/bin/git", "-c", "core.hooksPath=/dev/null",
            "-c", "core.fsmonitor=false", "-C", str(source), *arguments,
        ],
        check=True, text=not binary, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={
            "HOME": "/", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
            "PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_OPTIONAL_LOCKS": "0",
        },
        timeout=300, shell=False,
    )


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def render(source: Path, revision: str) -> dict:
    source = source.resolve(strict=True)
    if not (source / ".git").is_dir():
        raise ValueError("source_repository_must_be_git_checkout")
    if not REVISION_RE.fullmatch(revision):
        raise ValueError("revision_must_be_full_lowercase_hex")
    resolved = run_git(source, "rev-parse", "--verify", f"{revision}^{{commit}}")
    if resolved.stdout.strip().lower() != revision:
        raise ValueError("revision_resolution_mismatch")
    commit = run_git(source, "cat-file", "commit", revision, binary=True).stdout
    tree_line = commit.splitlines()[0].decode("ascii", errors="strict")
    if not tree_line.startswith("tree ") or not REVISION_RE.fullmatch(tree_line[5:]):
        raise ValueError("commit_tree_invalid")
    with tempfile.TemporaryDirectory(prefix="virtuoso-release-trust-") as temporary:
        archive = Path(temporary) / "release.tar"
        run_git(source, "archive", "--format=tar", f"--output={archive}", revision)
        archive_sha256 = sha256_file(archive)
    return {
        "schema_version": 1,
        "source_repository": str(source),
        "revisions": {
            revision: {
                "tree": tree_line[5:],
                "commit_sha256": hashlib.sha256(commit).hexdigest(),
                "archive_sha256": archive_sha256,
            }
        },
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.output.exists() or args.output.is_symlink():
        parser.error("output_must_not_exist")
    payload = render(args.source, args.revision)
    descriptor = os.open(
        args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
