#!/usr/bin/env python3
"""Operator side of the daemon-side review hold POC: Ed25519 key, request check, signed ACCEPT.

The daemon holds only the operator's PUBLIC key. An ACCEPT is a signature over the exact context the
patched daemon published in ``request-<session>-<task>.json`` plus a fresh random nonce. This module
never writes the private key anywhere: the library functions take the 32-byte seed as an in-memory
argument, and the CLI reads it from the controlling terminal without echo (never argv, env or a
file). Anything a same-UID agent can read (files, env, argv, pipes via /proc/<pid>/fd) must never
carry the seed.

Ed25519 is the RFC 8032 reference construction in pure Python (stdlib only, no dependency to pin);
the daemon verifies with Node's built-in ``crypto.verify``. Signing is not constant-time: acceptable
for a local, model-free POC, not for a hardened operator tool.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any, Dict, Optional

# ---- RFC 8032 Ed25519 (reference) ----
_P = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_I = pow(2, (_P - 1) // 4, _P)


def _xrecover(y: int) -> int:
    xx = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P)
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P != 0:
        x = (x * _I) % _P
    if x % 2 != 0:
        x = _P - x
    return x


_BY = 4 * pow(5, _P - 2, _P) % _P
_B = (_xrecover(_BY), _BY, 1, _xrecover(_BY) * _BY % _P)


def _add(p, q):
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a = (y1 - x1) * (y2 - x2) % _P
    b = (y1 + x1) * (y2 + x2) % _P
    c = t1 * 2 * _D * t2 % _P
    d = z1 * 2 * z2 % _P
    e, f, g, h = b - a, d - c, d + c, b + a
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _mul(s: int, p):
    q = (0, 1, 1, 0)
    while s > 0:
        if s & 1:
            q = _add(q, p)
        p = _add(p, p)
        s >>= 1
    return q


def _encode_point(p) -> bytes:
    x, y, z, _t = p
    zi = pow(z, _P - 2, _P)
    x, y = x * zi % _P, y * zi % _P
    return int.to_bytes(y | ((x & 1) << 255), 32, "little")


def _expand(seed: bytes):
    if len(seed) != 32:
        raise ValueError("Ed25519 seed must be 32 bytes")
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a, h[32:]


def public_key(seed: bytes) -> bytes:
    a, _prefix = _expand(seed)
    return _encode_point(_mul(a, _B))


def sign(seed: bytes, message: bytes) -> bytes:
    a, prefix = _expand(seed)
    pub = _encode_point(_mul(a, _B))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _L
    big_r = _encode_point(_mul(r, _B))
    k = int.from_bytes(hashlib.sha512(big_r + pub + message).digest(), "little") % _L
    s = (r + k * a) % _L
    return big_r + int.to_bytes(s, 32, "little")


def public_key_b64url(seed: bytes) -> str:
    return base64.urlsafe_b64encode(public_key(seed)).decode("ascii").rstrip("=")


# ---- protocol (must match review_hold_gate.js) ----
SIGNED_FIELDS = ("v", "kind", "instance", "session", "plan", "prev", "task", "taskDigest", "workspace", "base", "snapshot")


def canonical(value: Any) -> str:
    """Same canonical JSON as the daemon block: sorted keys, no spaces, raw UTF-8."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def task_digest(task_body: Dict[str, Any]) -> str:
    return hashlib.sha256(canonical(task_body).encode("utf-8")).hexdigest()


class ReviewRequestError(ValueError):
    pass


def load_request(path: Path) -> Dict[str, Any]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("kind") != "ordewell-review-accept" or data.get("v") != 1:
        raise ReviewRequestError("not a review-hold request")
    missing = [f for f in SIGNED_FIELDS if f not in data]
    if missing:
        raise ReviewRequestError(f"request lacks {missing}")
    if not isinstance(data.get("taskBody"), dict) or task_digest(data["taskBody"]) != data["taskDigest"]:
        raise ReviewRequestError("the request's task body does not match its digest")
    return data


def check_request(request: Dict[str, Any], *, session: str, prev: str, task: str, workspace: Path,
                  base: str, snapshot: str) -> None:
    """The operator's own expectations, checked before anything is signed."""
    expected = {"session": session, "prev": prev, "task": task, "workspace": str(Path(workspace).resolve()),
                "base": base, "snapshot": snapshot}
    wrong = {k: (request.get(k), v) for k, v in expected.items() if request.get(k) != v}
    if wrong:
        raise ReviewRequestError(f"request context differs from what the operator reviewed: {sorted(wrong)}")


def build_accept(seed: bytes, request: Dict[str, Any], *, nonce: Optional[str] = None) -> Dict[str, Any]:
    payload = {f: request[f] for f in SIGNED_FIELDS}
    payload["nonce"] = nonce or os.urandom(16).hex()
    signature = sign(seed, canonical(payload).encode("utf-8"))
    return {"payload": payload, "signature": base64.b64encode(signature).decode("ascii")}


def write_accept(directory: Path, accept: Dict[str, Any]) -> Path:
    directory = Path(directory)
    final = directory / f"accept-{accept['payload']['task']}-{accept['payload']['nonce'][:16]}.json"
    tmp = directory / f".tmp-{os.getpid()}-{os.urandom(4).hex()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(accept) + "\n")
    os.rename(tmp, final)
    return final


def _seed_from_tty(prompt: str) -> bytes:
    text = getpass.getpass(prompt).strip()
    seed = bytes.fromhex(text)
    if len(seed) != 32:
        raise SystemExit("the operator seed must be 64 hex characters")
    return seed


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Operator ACCEPT for the Ordewell review hold POC")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("pubkey", help="print the base64url public key for the seed typed at the terminal")
    p_acc = sub.add_parser("accept", help="verify a daemon request against what you reviewed, then sign it")
    p_acc.add_argument("--request", required=True, type=Path)
    p_acc.add_argument("--session", required=True)
    p_acc.add_argument("--prev", required=True)
    p_acc.add_argument("--task", required=True)
    p_acc.add_argument("--workspace", required=True, type=Path)
    p_acc.add_argument("--base", required=True)
    p_acc.add_argument("--snapshot", required=True, help="the commit you reviewed")
    args = parser.parse_args(argv)
    if args.cmd == "pubkey":
        print(public_key_b64url(_seed_from_tty("operator seed (hex, not echoed): ")))
        return 0
    request = load_request(args.request)
    check_request(request, session=args.session, prev=args.prev, task=args.task, workspace=args.workspace,
                  base=args.base, snapshot=args.snapshot)
    print(json.dumps(request["taskBody"], indent=2))
    seed = _seed_from_tty(f"ACCEPT {args.task} after {args.prev} at {args.snapshot[:12]}? operator seed: ")
    path = write_accept(args.request.parent, build_accept(seed, request))
    print(str(path))
    return 0


if __name__ == "__main__":
    sys.exit(main())
