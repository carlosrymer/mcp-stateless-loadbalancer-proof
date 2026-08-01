"""One MCP server implemented against two protocol revisions.

MODE=session        -> Streamable HTTP as specified in 2025-11-25: `initialize`
                       handshake, `Mcp-Session-Id` header, per-replica in-memory
                       session state.
MODE=session_redis  -> identical protocol, but session state lives in Redis so
                       that any replica can serve any session (the classic
                       "shared session store" workaround).
MODE=stateless      -> Streamable HTTP as specified in 2026-07-28: no handshake,
                       no session header, per-request `_meta` metadata mirrored
                       into `Mcp-Method` / `Mcp-Name` headers, and cross-call
                       state carried in explicit server-minted handles.

Written as a bare ASGI app so the request path has no framework overhead that
could contaminate the latency comparison.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any

from . import handles, tools

MODE = os.environ.get("MODE", "stateless")
REPLICA_ID = os.environ.get("REPLICA_ID", "replica-?")

PROTOCOL_VERSION_STATELESS = "2026-07-28"
PROTOCOL_VERSION_SESSION = "2025-11-25"
SUPPORTED_VERSIONS = (
    [PROTOCOL_VERSION_STATELESS] if MODE == "stateless" else [PROTOCOL_VERSION_SESSION]
)

SERVER_INFO = {"name": "campaign-analytics", "version": "1.0.0", "replicaId": REPLICA_ID}

# Error codes. -32020..-32099 is the range the 2026-07-28 spec reserves for itself.
HEADER_MISMATCH = -32020
UNSUPPORTED_PROTOCOL_VERSION = -32022
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
SESSION_NOT_FOUND = -32001  # implementation-defined, 2025-11-25-era server

# --------------------------------------------------------------------------------------
# State backends
# --------------------------------------------------------------------------------------

_LOCAL_SESSIONS: dict[str, dict[str, Any]] = {}
_redis = None


def _redis_client():
    global _redis
    if _redis is None:
        import redis  # imported lazily so the stateless image need not use it

        _redis = redis.Redis.from_url(
            os.environ.get("REDIS_URL", "redis://redis:6379/0"), decode_responses=True
        )
    return _redis


class StatelessHandleState:
    """2026-07-28 strategy: cross-call state is an authenticated, self-contained handle."""

    def put_analysis(self, payload: dict) -> str:
        return handles.mint(payload)

    def get_analysis(self, ref: str) -> dict:
        try:
            return handles.read(ref)
        except Exception as exc:  # noqa: BLE001
            raise tools.ToolError(f"invalid analysis_ref: {exc}") from exc


class LocalSessionState:
    """Pre-2026 strategy: cross-call state lives in this replica's memory."""

    def __init__(self, session_id: str):
        self.session_id = session_id

    def put_analysis(self, payload: dict) -> str:
        ref = f"ana_{uuid.uuid4().hex[:16]}"
        _LOCAL_SESSIONS[self.session_id]["analyses"][ref] = payload
        return ref

    def get_analysis(self, ref: str) -> dict:
        found = _LOCAL_SESSIONS.get(self.session_id, {}).get("analyses", {}).get(ref)
        if found is None:
            raise tools.StateUnavailable(
                f"analysis {ref!r} was created on a different replica and is not visible from "
                f"{REPLICA_ID}"
            )
        return found


class RedisSessionState:
    """The workaround: shared session store, so any replica can serve any session."""

    def __init__(self, session_id: str):
        self.session_id = session_id

    def put_analysis(self, payload: dict) -> str:
        ref = f"ana_{uuid.uuid4().hex[:16]}"
        _redis_client().setex(f"analysis:{self.session_id}:{ref}", 3600, json.dumps(payload))
        return ref

    def get_analysis(self, ref: str) -> dict:
        raw = _redis_client().get(f"analysis:{self.session_id}:{ref}")
        if raw is None:
            raise tools.StateUnavailable(f"analysis {ref!r} not found in shared store")
        return json.loads(raw)


# --------------------------------------------------------------------------------------
# Session lifecycle (session modes only)
# --------------------------------------------------------------------------------------


def _create_session() -> str:
    sid = uuid.uuid4().hex
    if MODE == "session_redis":
        _redis_client().setex(f"session:{sid}", 3600, json.dumps({"created": time.time()}))
    else:
        _LOCAL_SESSIONS[sid] = {"created": time.time(), "analyses": {}}
    return sid


def _session_exists(sid: str) -> bool:
    if MODE == "session_redis":
        return bool(_redis_client().exists(f"session:{sid}"))
    return sid in _LOCAL_SESSIONS


def _delete_session(sid: str) -> None:
    if MODE == "session_redis":
        _redis_client().delete(f"session:{sid}")
    else:
        _LOCAL_SESSIONS.pop(sid, None)


# --------------------------------------------------------------------------------------
# JSON-RPC helpers
# --------------------------------------------------------------------------------------


def _ok(req_id: Any, result: dict, *, stateless: bool) -> dict:
    if stateless:
        result = {**result, "resultType": "complete"}
        meta = dict(result.get("_meta") or {})
        meta["io.modelcontextprotocol/serverInfo"] = SERVER_INFO
        result["_meta"] = meta
    else:
        result = {**result, "_meta": {**(result.get("_meta") or {}), "replicaId": REPLICA_ID}}
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _err(req_id: Any, code: int, message: str, data: dict | None = None) -> dict:
    error: dict[str, Any] = {"code": code, "message": message}
    if data:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": error}


def _tool_result(payload: dict, *, is_error: bool = False) -> dict:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, separators=(",", ":"))}],
        "structuredContent": payload,
        "isError": is_error,
    }


# --------------------------------------------------------------------------------------
# Method dispatch
# --------------------------------------------------------------------------------------

CACHEABLE = {"ttlMs": 60000, "cacheScope": "public"}


def _handle_tools_list() -> dict:
    # 2026-07-28 asks for a deterministic order to help client-side and prompt caches.
    return {"tools": sorted(tools.TOOLS, key=lambda t: t["name"]), **CACHEABLE}


def _handle_tools_call(params: dict, state) -> dict:
    name = params.get("name")
    args = params.get("arguments") or {}
    if name not in tools.TOOL_NAMES:
        raise KeyError(name)
    try:
        payload = tools.call_tool(name, args, state)
    except tools.ToolError as exc:
        return _tool_result({"error": str(exc)}, is_error=True)
    return _tool_result(payload)


def _handle_discover() -> dict:
    return {
        "supportedVersions": SUPPORTED_VERSIONS,
        "capabilities": {"tools": {"listChanged": False}, "extensions": {}},
        **CACHEABLE,
    }


# --------------------------------------------------------------------------------------
# ASGI application
# --------------------------------------------------------------------------------------


async def _read_body(receive) -> bytes:
    chunks = []
    while True:
        message = await receive()
        chunks.append(message.get("body", b""))
        if not message.get("more_body"):
            break
    return b"".join(chunks)


async def _send_json(send, status: int, payload: dict | None, extra_headers: list | None = None):
    body = b"" if payload is None else json.dumps(payload).encode()
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()),
        (b"x-replica-id", REPLICA_ID.encode()),
        (b"x-server-mode", MODE.encode()),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


def _header(scope, name: str) -> str | None:
    target = name.lower().encode()
    for key, value in scope["headers"]:
        if key.lower() == target:
            return value.decode()
    return None


async def app(scope, receive, send):
    if scope["type"] != "http":
        return
    path = scope["path"]
    method = scope["method"]

    if path == "/healthz":
        await _send_json(send, 200, {"ok": True, "replica": REPLICA_ID, "mode": MODE})
        return

    if path != "/mcp":
        await _send_json(send, 404, {"error": "not found"})
        return

    if MODE == "stateless":
        await _stateless_endpoint(scope, receive, send, method)
    else:
        await _session_endpoint(scope, receive, send, method)


# ---------------------------------- 2026-07-28 ----------------------------------------


async def _stateless_endpoint(scope, receive, send, method: str):
    if method in ("GET", "DELETE"):
        # The GET stream and session-termination DELETE of earlier revisions are gone.
        await _send_json(send, 405, {"error": f"{method} not allowed on the MCP endpoint"})
        return
    if method != "POST":
        await _send_json(send, 405, {"error": "method not allowed"})
        return

    raw = await _read_body(receive)
    try:
        message = json.loads(raw)
    except Exception:  # noqa: BLE001
        await _send_json(send, 400, _err(None, INVALID_REQUEST, "malformed JSON body"))
        return

    req_id = message.get("id")
    rpc_method = message.get("method")
    params = message.get("params") or {}
    meta = params.get("_meta") or {}

    hdr_version = _header(scope, "MCP-Protocol-Version")
    body_version = meta.get("io.modelcontextprotocol/protocolVersion")
    hdr_method = _header(scope, "Mcp-Method")
    hdr_name = _header(scope, "Mcp-Name")

    if hdr_version is None:
        await _send_json(
            send, 400, _err(req_id, HEADER_MISMATCH, "missing required MCP-Protocol-Version header")
        )
        return
    if hdr_version != body_version:
        await _send_json(
            send,
            400,
            _err(
                req_id,
                HEADER_MISMATCH,
                f"Header mismatch: MCP-Protocol-Version {hdr_version!r} does not match body "
                f"_meta value {body_version!r}",
            ),
        )
        return
    if hdr_version not in SUPPORTED_VERSIONS:
        await _send_json(
            send,
            400,
            _err(
                req_id,
                UNSUPPORTED_PROTOCOL_VERSION,
                f"unsupported protocol version {hdr_version!r}",
                {"supported": SUPPORTED_VERSIONS},
            ),
        )
        return
    if hdr_method != rpc_method:
        await _send_json(
            send,
            400,
            _err(
                req_id,
                HEADER_MISMATCH,
                f"Header mismatch: Mcp-Method {hdr_method!r} does not match body method "
                f"{rpc_method!r}",
            ),
        )
        return

    if rpc_method == "server/discover":
        await _send_json(send, 200, _ok(req_id, _handle_discover(), stateless=True))
        return

    if rpc_method == "tools/list":
        await _send_json(send, 200, _ok(req_id, _handle_tools_list(), stateless=True))
        return

    if rpc_method == "tools/call":
        body_name = params.get("name")
        if hdr_name != body_name:
            await _send_json(
                send,
                400,
                _err(
                    req_id,
                    HEADER_MISMATCH,
                    f"Header mismatch: Mcp-Name header value {hdr_name!r} does not match body "
                    f"value {body_name!r}",
                ),
            )
            return
        try:
            result = _handle_tools_call(params, StatelessHandleState())
        except KeyError:
            await _send_json(
                send, 404, _err(req_id, METHOD_NOT_FOUND, f"unknown tool {body_name!r}")
            )
            return
        await _send_json(send, 200, _ok(req_id, result, stateless=True))
        return

    await _send_json(send, 404, _err(req_id, METHOD_NOT_FOUND, f"unknown method {rpc_method!r}"))


# ---------------------------------- 2025-11-25 ----------------------------------------


async def _session_endpoint(scope, receive, send, method: str):
    session_header = _header(scope, "Mcp-Session-Id")

    if method == "DELETE":
        if session_header:
            _delete_session(session_header)
        await _send_json(send, 204, None)
        return
    if method == "GET":
        # Standalone SSE stream; unused by this demo but part of the older transport.
        await _send_json(send, 405, {"error": "SSE stream not implemented in this demo"})
        return
    if method != "POST":
        await _send_json(send, 405, {"error": "method not allowed"})
        return

    raw = await _read_body(receive)
    try:
        message = json.loads(raw)
    except Exception:  # noqa: BLE001
        await _send_json(send, 400, _err(None, INVALID_REQUEST, "malformed JSON body"))
        return

    req_id = message.get("id")
    rpc_method = message.get("method")
    params = message.get("params") or {}

    if rpc_method == "initialize":
        sid = _create_session()
        result = {
            "protocolVersion": PROTOCOL_VERSION_SESSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
        }
        await _send_json(
            send,
            200,
            _ok(req_id, result, stateless=False),
            extra_headers=[(b"mcp-session-id", sid.encode())],
        )
        return

    if rpc_method == "notifications/initialized":
        await _send_json(send, 202, None)
        return

    if not session_header:
        await _send_json(
            send,
            400,
            _err(req_id, INVALID_REQUEST, "Bad Request: Mcp-Session-Id header is required"),
        )
        return

    if not _session_exists(session_header):
        # This is the failure mode the 2026-07-28 revision eliminates: the request is
        # perfectly valid, it simply arrived at a replica that has never heard of this
        # session.
        await _send_json(
            send,
            404,
            _err(
                req_id,
                SESSION_NOT_FOUND,
                f"Session not found: {session_header} is unknown to {REPLICA_ID}",
                {"replicaId": REPLICA_ID, "reason": "session_not_found"},
            ),
        )
        return

    state = RedisSessionState(session_header) if MODE == "session_redis" else LocalSessionState(
        session_header
    )

    if rpc_method == "tools/list":
        await _send_json(send, 200, _ok(req_id, _handle_tools_list(), stateless=False))
        return

    if rpc_method == "tools/call":
        try:
            result = _handle_tools_call(params, state)
        except KeyError:
            await _send_json(
                send, 404, _err(req_id, METHOD_NOT_FOUND, f"unknown tool {params.get('name')!r}")
            )
            return
        except tools.StateUnavailable as exc:
            await _send_json(
                send,
                404,
                _err(
                    req_id,
                    SESSION_NOT_FOUND,
                    str(exc),
                    {"replicaId": REPLICA_ID, "reason": "session_state_unavailable"},
                ),
            )
            return
        await _send_json(send, 200, _ok(req_id, result, stateless=False))
        return

    await _send_json(send, 404, _err(req_id, METHOD_NOT_FOUND, f"unknown method {rpc_method!r}"))
