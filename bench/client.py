"""Minimal MCP clients for both protocol revisions, plus a shared error taxonomy.

I wrote these by hand rather than using an SDK so that every byte on the wire is
something I chose deliberately, and so the two revisions are exercised through
the same code path.
"""

from __future__ import annotations

import itertools
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

PROTOCOL_STATELESS = "2026-07-28"
PROTOCOL_SESSION = "2025-11-25"

CLIENT_INFO = {"name": "lb-proof-bench", "version": "1.0.0"}

_ids = itertools.count(1)


@dataclass
class Outcome:
    ok: bool
    status: int
    latency_ms: float
    category: str
    replica: str | None = None
    detail: str | None = None
    result: dict | None = None
    method: str | None = None
    tool: str | None = None
    meta: dict = field(default_factory=dict)


def _classify(status: int, body: dict | None) -> tuple[bool, str, str | None]:
    if status in (200, 202, 204):
        if body and isinstance(body.get("error"), dict):
            err = body["error"]
            return False, "jsonrpc_error", f'{err.get("code")}: {err.get("message")}'
        result = (body or {}).get("result") or {}
        if result.get("isError"):
            text = ""
            for block in result.get("content") or []:
                text += block.get("text", "")
            return False, "tool_error", text[:300]
        return True, "ok", None

    err = (body or {}).get("error") or {}
    code = err.get("code")
    data = err.get("data") or {}
    reason = data.get("reason")
    message = err.get("message")

    if reason == "session_not_found" or (status == 404 and code == -32001 and not reason):
        return False, "session_not_found", message
    if reason == "session_state_unavailable":
        return False, "session_state_unavailable", message
    if code == -32020:
        return False, "header_mismatch", message
    if code == -32022:
        return False, "unsupported_protocol_version", message
    if code == -32601:
        return False, "method_not_found", message
    if status == 400:
        return False, "bad_request", message
    if 500 <= status < 600:
        return False, "http_5xx", message or f"HTTP {status}"
    return False, f"http_{status}", message


async def _post(
    http: httpx.AsyncClient, url: str, headers: dict[str, str], payload: dict
) -> Outcome:
    started = time.perf_counter()
    try:
        response = await http.post(url, json=payload, headers=headers)
    except Exception as exc:  # noqa: BLE001
        return Outcome(
            ok=False,
            status=0,
            latency_ms=(time.perf_counter() - started) * 1000,
            category="transport_error",
            detail=f"{type(exc).__name__}: {exc}",
            method=payload.get("method"),
            tool=(payload.get("params") or {}).get("name"),
        )
    latency_ms = (time.perf_counter() - started) * 1000
    try:
        body = response.json() if response.content else None
    except Exception:  # noqa: BLE001
        body = None
    ok, category, detail = _classify(response.status_code, body)
    return Outcome(
        ok=ok,
        status=response.status_code,
        latency_ms=latency_ms,
        category=category,
        replica=response.headers.get("x-replica-id"),
        detail=detail,
        result=(body or {}).get("result") if body else None,
        method=payload.get("method"),
        tool=(payload.get("params") or {}).get("name"),
    )


class StatelessClient:
    """A 2026-07-28 client: no handshake, per-request metadata, no session id."""

    protocol = PROTOCOL_STATELESS

    def __init__(self, http: httpx.AsyncClient, base_url: str):
        self.http = http
        self.url = base_url.rstrip("/") + "/mcp"

    def _envelope(self, method: str, params: dict[str, Any] | None) -> tuple[dict, dict]:
        params = dict(params or {})
        params["_meta"] = {
            "io.modelcontextprotocol/protocolVersion": PROTOCOL_STATELESS,
            "io.modelcontextprotocol/clientInfo": CLIENT_INFO,
            "io.modelcontextprotocol/clientCapabilities": {},
        }
        payload = {"jsonrpc": "2.0", "id": next(_ids), "method": method, "params": params}
        headers = {
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOL_STATELESS,
            "Mcp-Method": method,
        }
        # `Mcp-Name` is required for tools/call, resources/read and prompts/get.
        name = params.get("name") or params.get("uri")
        if method in ("tools/call", "resources/read", "prompts/get") and name:
            headers["Mcp-Name"] = name
        return payload, headers

    async def discover(self) -> Outcome:
        payload, headers = self._envelope("server/discover", {})
        return await _post(self.http, self.url, headers, payload)

    async def list_tools(self) -> Outcome:
        payload, headers = self._envelope("tools/list", {})
        return await _post(self.http, self.url, headers, payload)

    async def call_tool(self, name: str, arguments: dict | None = None) -> Outcome:
        payload, headers = self._envelope("tools/call", {"name": name, "arguments": arguments or {}})
        return await _post(self.http, self.url, headers, payload)

    async def open(self) -> list[Outcome]:
        """No handshake exists in this revision, so opening a connection costs nothing."""
        return []


class SessionClient:
    """A 2025-11-25 client: `initialize` handshake plus an `Mcp-Session-Id` header."""

    protocol = PROTOCOL_SESSION

    def __init__(self, http: httpx.AsyncClient, base_url: str, affinity_key: str | None = None):
        self.http = http
        self.url = base_url.rstrip("/") + "/mcp"
        self.session_id: str | None = None
        self.init_replica: str | None = None
        # Only set for the sticky topology that routes on a client-supplied key. Sending
        # this is itself a client-side change that session affinity forces on you.
        self.affinity_key = affinity_key

    async def open(self) -> list[Outcome]:
        payload = {
            "jsonrpc": "2.0",
            "id": next(_ids),
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_SESSION,
                "capabilities": {},
                "clientInfo": CLIENT_INFO,
            },
        }
        headers = {"Accept": "application/json, text/event-stream"}
        if self.affinity_key:
            headers["X-Client-Instance"] = self.affinity_key
        started = time.perf_counter()
        response = await self.http.post(self.url, json=payload, headers=headers)
        latency_ms = (time.perf_counter() - started) * 1000
        self.session_id = response.headers.get("mcp-session-id")
        self.init_replica = response.headers.get("x-replica-id")
        body = response.json() if response.content else None
        ok, category, detail = _classify(response.status_code, body)
        init = Outcome(
            ok=ok,
            status=response.status_code,
            latency_ms=latency_ms,
            category=category,
            replica=self.init_replica,
            detail=detail,
            method="initialize",
        )
        # `notifications/initialized` is a notification, not a request; it is recorded
        # separately and never counted in the failure-rate denominator.
        notify = {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
        try:
            await self.http.post(self.url, json=notify, headers=self._headers())
        except Exception:  # noqa: BLE001
            pass
        return [init]

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOL_SESSION,
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.affinity_key:
            headers["X-Client-Instance"] = self.affinity_key
        return headers

    async def list_tools(self) -> Outcome:
        payload = {"jsonrpc": "2.0", "id": next(_ids), "method": "tools/list", "params": {}}
        return await _post(self.http, self.url, self._headers(), payload)

    async def call_tool(self, name: str, arguments: dict | None = None) -> Outcome:
        payload = {
            "jsonrpc": "2.0",
            "id": next(_ids),
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        }
        return await _post(self.http, self.url, self._headers(), payload)


TOPOLOGIES = {
    "session-rr": {
        "label": "A. Session-based, plain round-robin",
        "client": "session",
        "port": 8103,
        "replicas": 3,
        "extra_infra": [],
    },
    "session-sticky-naive": {
        "label": "A1. Session-based, sticky routing on Mcp-Session-Id",
        "client": "session",
        "port": 8403,
        "replicas": 3,
        "extra_infra": ["consistent-hash LB routing on Mcp-Session-Id"],
    },
    "session-sticky-affinity": {
        "label": "A2. Session-based, sticky routing on a client affinity key",
        "client": "session",
        "port": 8404,
        "replicas": 3,
        "affinity": True,
        "extra_infra": [
            "consistent-hash LB routing on X-Client-Instance",
            "client change: every request must carry a stable affinity key",
        ],
    },
    "session-redis": {
        "label": "A3. Session-based, shared Redis session store, round-robin",
        "client": "session",
        "port": 8303,
        "replicas": 3,
        "extra_infra": ["Redis 7 shared session store", "network hop per stateful call"],
    },
    "stateless-rr": {
        "label": "B. Stateless (2026-07-28), plain round-robin",
        "client": "stateless",
        "port": 8203,
        "replicas": 3,
        "extra_infra": [],
    },
}

# Only exercised by the replica-kill experiment: the same stateless replicas, behind an
# nginx that is permitted to retry a failed POST against the next upstream.
KILL_ONLY_TOPOLOGIES = {
    "stateless-rr-retry": {
        "label": "B+. Stateless, round-robin, POST retry enabled",
        "client": "stateless",
        "port": 8206,
        "replicas": 3,
        "extra_infra": ["nginx proxy_next_upstream ... non_idempotent (one config line)"],
    },
}

SWEEP_PORTS = {
    "session-rr": {2: 8102, 3: 8103, 4: 8104, 5: 8105},
    "stateless-rr": {2: 8202, 3: 8203, 4: 8204, 5: 8205},
}


def make_client(topology: str, http: httpx.AsyncClient, affinity_key: str | None = None):
    spec = {**TOPOLOGIES, **KILL_ONLY_TOPOLOGIES}[topology]
    base_url = f"http://127.0.0.1:{spec['port']}"
    if spec["client"] == "stateless":
        return StatelessClient(http, base_url)
    return SessionClient(http, base_url, affinity_key if spec.get("affinity") else None)
