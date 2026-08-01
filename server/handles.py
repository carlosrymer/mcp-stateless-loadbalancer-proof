"""Explicit, server-minted handles — the 2026-07-28 replacement for session state.

The spec's guidance for servers that need to carry state across calls is to
"mint an explicit handle from a tool" and have the caller pass it back as an
ordinary tool argument. I make the handle *self-contained*: the payload is
encoded into the handle itself and authenticated with an HMAC over a shared
secret. Any replica can therefore validate and read a handle it never issued,
with no shared datastore involved.
"""

from __future__ import annotations

import base64
import hmac
import json
import os
from hashlib import sha256

_SECRET = os.environ.get("HANDLE_SECRET", "frontier-demo-handle-secret").encode()


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64d(txt: str) -> bytes:
    return base64.urlsafe_b64decode(txt + "=" * (-len(txt) % 4))


def mint(payload: dict) -> str:
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    sig = hmac.new(_SECRET, body, sha256).digest()[:16]
    return f"anl_{_b64e(body)}.{_b64e(sig)}"


def read(handle: str) -> dict:
    if not handle.startswith("anl_") or "." not in handle:
        raise ValueError("malformed analysis handle")
    body_b64, sig_b64 = handle[4:].split(".", 1)
    body = _b64d(body_b64)
    expected = hmac.new(_SECRET, body, sha256).digest()[:16]
    if not hmac.compare_digest(expected, _b64d(sig_b64)):
        raise ValueError("analysis handle failed signature check")
    return json.loads(body)
