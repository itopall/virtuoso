#!/usr/bin/env python3
"""Apply / verify / roll back the daemon-side review-hold POC patch for @ordewell/core 0.13.1.

The patch is never applied in place. ``apply`` copies a lockfile-installed ``node_modules`` tree
(``npm ci`` of drivers/ordewell-0.13.1-npm) into a NEW output directory and patches only the copy's
``@ordewell/core/dist/index.js``. The source tree, host node_modules and global packages stay
untouched. Every step is fail-closed:

* unsupported version: package versions must be exactly 0.13.1 and the source core / web files must
  match the pinned SHA256 (anything else is refused);
* each of the three anchors must occur exactly once;
* the patched core must hash to ``PATCHED_CORE_SHA256`` (pinned below) — the inserted block is
  ``review_hold_gate.js`` from this directory, whose SHA256 is pinned too;
* re-running ``apply`` on an output that already verifies is a no-op (idempotent); an output that
  exists but does not verify is refused, never repaired;
* ``rollback`` removes only a directory that carries this tool's marker file.

No secret is read or written. The daemon is pointed at ``<out>/node_modules/@ordewell/web/dist/server/main.js``.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any, Dict, List, Optional

HERE = Path(__file__).resolve().parent

PINNED_VERSION = "0.13.1"
PINNED_CORE_SHA256 = "e06b72b8263aa741158a5b0e473d5eb1a4f6741d14121524ad9312c281fd1712"
PINNED_WEB_MAIN_SHA256 = "cb396605cb2c39f52cdc4f918205f079a133570a8b633430dae16b81540c03b9"
GATE_BLOCK_FILE = HERE / "review_hold_gate.js"
GATE_BLOCK_SHA256 = "028dff12db4e87c9a5d2e1ac7a0ba86e81e654cd4f912f147f16b850db993132"
PATCHED_CORE_SHA256 = "c8898cacab6a139eb6cafc1959334951730105d9a26f8a42798c4d79e7bd9120"
MARKER_NAME = ".virtuoso-review-hold-patch.json"

CORE_REL = Path("node_modules/@ordewell/core/dist/index.js")
WEB_MAIN_REL = Path("node_modules/@ordewell/web/dist/server/main.js")

# (anchor, replacement) — each anchor must occur exactly once in the pinned core.
CLASS_ANCHOR = "var TaskOrchestrator = class _TaskOrchestrator {\n"
REFUSAL_ANCHOR = (
    "    if (!task2) return `There is no task \"${taskId}\" in this plan any more.`;\n"
    "    if (task2.status === \"skipped\" && !revives)"
)
REFUSAL_REPLACEMENT = (
    "    if (!task2) return `There is no task \"${taskId}\" in this plan any more.`;\n"
    "    const reviewHeld = __owReviewHold.refusal(this, task2);\n"
    "    if (reviewHeld) return reviewHeld;\n"
    "    if (task2.status === \"skipped\" && !revives)"
)
CLAIM_ANCHOR = (
    "    const refused7 = this.startRefusal(taskId, admission, opts);\n"
    "    if (refused7) return { refused: refused7 };\n"
    "    const task2 = this.store.get(taskId);\n"
    "    const reserved = this.leases.reserve(this.attemptRequest(task2));\n"
)
CLAIM_REPLACEMENT = (
    "    const refused7 = this.startRefusal(taskId, admission, opts);\n"
    "    if (refused7) return { refused: refused7 };\n"
    "    const reviewTaken = __owReviewHold.consume(this, taskId);\n"
    "    if (reviewTaken) return { refused: reviewTaken };\n"
    "    const task2 = this.store.get(taskId);\n"
    "    const reserved = this.leases.reserve(this.attemptRequest(task2));\n"
)


class PatchError(RuntimeError):
    """Raised for every refusal: the caller must treat it as fail-closed."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(Path(path).read_bytes())


def _package_version(file_in_package: Path) -> Optional[str]:
    for parent in list(file_in_package.parents)[:4]:
        pkg = parent / "package.json"
        if pkg.is_file():
            try:
                return json.loads(pkg.read_text(encoding="utf-8")).get("version")
            except (OSError, ValueError):
                return None
    return None


def gate_block() -> str:
    data = GATE_BLOCK_FILE.read_bytes()
    if GATE_BLOCK_SHA256.startswith("__"):
        raise PatchError("gate block hash is not pinned")
    if sha256_bytes(data) != GATE_BLOCK_SHA256:
        raise PatchError(f"review_hold_gate.js sha256 {sha256_bytes(data)} != pinned {GATE_BLOCK_SHA256}")
    return data.decode("utf-8")


def _replace_once(text: str, anchor: str, replacement: str, label: str) -> str:
    count = text.count(anchor)
    if count != 1:
        raise PatchError(f"anchor {label!r} occurs {count} times (expected exactly 1): unsupported core build")
    return text.replace(anchor, replacement, 1)


def patched_core_text(original: str, block: str) -> str:
    out = _replace_once(original, CLASS_ANCHOR, block + CLASS_ANCHOR, "TaskOrchestrator class")
    out = _replace_once(out, REFUSAL_ANCHOR, REFUSAL_REPLACEMENT, "startRefusal")
    out = _replace_once(out, CLAIM_ANCHOR, CLAIM_REPLACEMENT, "claim")
    if "__owReviewHold" in original:
        raise PatchError("source core already contains the review hold block")
    return out


def check_source(prefix: Path) -> Dict[str, Any]:
    core, web = prefix / CORE_REL, prefix / WEB_MAIN_REL
    problems: List[str] = []
    for label, path, pinned in (("core", core, PINNED_CORE_SHA256), ("web", web, PINNED_WEB_MAIN_SHA256)):
        if not path.is_file():
            problems.append(f"{label}: missing {path}")
            continue
        version = _package_version(path)
        if version != PINNED_VERSION:
            problems.append(f"{label}: unsupported version {version!r} (only {PINNED_VERSION})")
        digest = sha256_file(path)
        if digest != pinned:
            problems.append(f"{label}: sha256 {digest} != pinned {pinned}")
    if problems:
        raise PatchError("; ".join(problems))
    return {"core_sha256": PINNED_CORE_SHA256, "web_main_sha256": PINNED_WEB_MAIN_SHA256}


def verify_output(out: Path) -> Dict[str, Any]:
    out = Path(out)
    marker = out / MARKER_NAME
    if not marker.is_file():
        raise PatchError(f"{out} carries no review-hold marker")
    core, web = out / CORE_REL, out / WEB_MAIN_REL
    if _package_version(core) != PINNED_VERSION or _package_version(web) != PINNED_VERSION:
        raise PatchError("patched output has an unsupported package version")
    core_digest, web_digest = sha256_file(core), sha256_file(web)
    if core_digest != PATCHED_CORE_SHA256:
        raise PatchError(f"patched core sha256 {core_digest} != pinned patched {PATCHED_CORE_SHA256}")
    if web_digest != PINNED_WEB_MAIN_SHA256:
        raise PatchError(f"web main sha256 {web_digest} != pinned {PINNED_WEB_MAIN_SHA256}")
    return {
        "status": "PATCHED_ARTIFACT_VERIFIED",
        "out": str(out),
        "web_server_main": str(web),
        "core_index_js": str(core),
        "patched_core_sha256": core_digest,
        "web_main_sha256": web_digest,
        "gate_block_sha256": GATE_BLOCK_SHA256,
    }


def apply(source_prefix: Path, out: Path) -> Dict[str, Any]:
    source_prefix, out = Path(source_prefix).resolve(), Path(out).resolve()
    if out == source_prefix or source_prefix in out.parents or out in source_prefix.parents:
        raise PatchError("output must be a separate directory, outside the source prefix")
    if out.exists():
        result = verify_output(out)  # idempotent: an already patched, verifying output is a no-op
        result["idempotent_noop"] = True
        return result
    check_source(source_prefix)
    block = gate_block()
    original = (source_prefix / CORE_REL).read_text(encoding="utf-8")
    patched = patched_core_text(original, block)
    if sha256_bytes(patched.encode("utf-8")) != PATCHED_CORE_SHA256:
        raise PatchError(
            f"patched core would hash to {sha256_bytes(patched.encode('utf-8'))}, not pinned {PATCHED_CORE_SHA256}"
        )
    staging = out.with_name(out.name + ".staging")
    if staging.exists():
        raise PatchError(f"stale staging directory {staging}: remove it explicitly")
    try:
        staging.mkdir(parents=True)
        shutil.copytree(source_prefix / "node_modules", staging / "node_modules", symlinks=True)
        core = staging / CORE_REL
        core.chmod(0o644)
        core.write_text(patched, encoding="utf-8")
        (staging / MARKER_NAME).write_text(
            json.dumps({"tool": "virtuoso review_hold_patch", "version": PINNED_VERSION,
                        "patched_core_sha256": PATCHED_CORE_SHA256}, indent=2) + "\n",
            encoding="utf-8",
        )
        staging.rename(out)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    # The source must still be the pristine pinned artifact (nothing was patched in place).
    check_source(source_prefix)
    result = verify_output(out)
    result["idempotent_noop"] = False
    return result


def rollback(out: Path) -> Dict[str, Any]:
    out = Path(out).resolve()
    if not out.exists():
        return {"status": "ROLLED_BACK", "out": str(out), "already_absent": True}
    if not (out / MARKER_NAME).is_file():
        raise PatchError(f"refusing to remove {out}: no review-hold marker")
    shutil.rmtree(out)
    return {"status": "ROLLED_BACK", "out": str(out), "already_absent": False}


def unified_diff(source_prefix: Path) -> str:
    check_source(Path(source_prefix))
    original = (Path(source_prefix) / CORE_REL).read_text(encoding="utf-8")
    patched = patched_core_text(original, gate_block())
    return "".join(difflib.unified_diff(
        original.splitlines(keepends=True), patched.splitlines(keepends=True),
        fromfile="a/@ordewell/core/dist/index.js", tofile="b/@ordewell/core/dist/index.js", n=2,
    ))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_apply = sub.add_parser("apply")
    p_apply.add_argument("--source-prefix", required=True, type=Path)
    p_apply.add_argument("--out", required=True, type=Path)
    p_verify = sub.add_parser("verify")
    p_verify.add_argument("--out", required=True, type=Path)
    p_rb = sub.add_parser("rollback")
    p_rb.add_argument("--out", required=True, type=Path)
    p_diff = sub.add_parser("diff")
    p_diff.add_argument("--source-prefix", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.cmd == "apply":
            result = apply(args.source_prefix, args.out)
        elif args.cmd == "verify":
            result = verify_output(args.out)
        elif args.cmd == "rollback":
            result = rollback(args.out)
        else:
            sys.stdout.write(unified_diff(args.source_prefix))
            return 0
    except PatchError as exc:
        print(json.dumps({"status": "BLOCKED_PATCH_REFUSED", "reason": str(exc)}))
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
