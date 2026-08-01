"""Runs every experiment against the running docker-compose topology and writes
auditable JSON artifacts into results/.

Usage:  python -m bench.run_all
"""

from __future__ import annotations

import asyncio
import collections
import json
import math
import platform
import subprocess
import sys
import time
from pathlib import Path

import httpx

from .client import (
    KILL_ONLY_TOPOLOGIES,
    SWEEP_PORTS,
    TOPOLOGIES,
    SessionClient,
    StatelessClient,
    make_client,
)

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "results"
RESULTS.mkdir(exist_ok=True)

COMPOSE_PROJECT = "mcp-stateless-loadbalancer-proof"

# The independent request mix used for the failure-rate sweep. No request depends on
# any other, so the only thing that can make one fail is the routing of that request.
INDEPENDENT_MIX = [
    ("tools/list", None, None),
    ("tools/call", "list_campaigns", {"status": "active"}),
    ("tools/call", "get_campaign_metrics", {"campaign_id": "cmp_1003"}),
    ("tools/call", "top_channels", {"limit": 3}),
]

REQUESTS_PER_SESSION = 60  # divisible by every replica count tested (2,3,4,5)
SESSIONS_PER_SWEEP = 20


def pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(p / 100 * len(ordered)) - 1))
    return round(ordered[idx], 3)


def summarise(outcomes: list) -> dict:
    total = len(outcomes)
    ok = sum(1 for o in outcomes if o.ok)
    taxonomy = collections.Counter(o.category for o in outcomes)
    replicas = collections.Counter(o.replica for o in outcomes if o.replica)
    lat_ok = [o.latency_ms for o in outcomes if o.ok]
    return {
        "requests": total,
        "succeeded": ok,
        "failed": total - ok,
        "failure_rate": round((total - ok) / total, 6) if total else None,
        "error_taxonomy": dict(taxonomy),
        "replica_distribution": dict(sorted(replicas.items())),
        "latency_ms": {
            "p50": pct(lat_ok, 50),
            "p95": pct(lat_ok, 95),
            "p99": pct(lat_ok, 99),
            "mean": round(sum(lat_ok) / len(lat_ok), 3) if lat_ok else None,
        },
    }


async def _issue(client, method: str, tool: str | None, args: dict | None):
    if method == "tools/list":
        return await client.list_tools()
    return await client.call_tool(tool, args)


# --------------------------------------------------------------------------------------
# Experiment 1 — failure-rate sweep vs replica count
# --------------------------------------------------------------------------------------


async def experiment_failure_rate_sweep() -> dict:
    print("[1/4] failure-rate sweep vs replica count")
    runs = []
    async with httpx.AsyncClient(timeout=20) as http:
        for topology, ports in SWEEP_PORTS.items():
            kind = TOPOLOGIES[topology]["client"]
            for replicas, port in sorted(ports.items()):
                base = f"http://127.0.0.1:{port}"
                outcomes, handshakes = [], []
                for _ in range(SESSIONS_PER_SWEEP):
                    client = (
                        StatelessClient(http, base) if kind == "stateless" else SessionClient(http, base)
                    )
                    handshakes.extend(await client.open())
                    for i in range(REQUESTS_PER_SESSION):
                        method, tool, args = INDEPENDENT_MIX[i % len(INDEPENDENT_MIX)]
                        outcomes.append(await _issue(client, method, tool, args))
                summary = summarise(outcomes)
                # With strict round-robin over N replicas, exactly 1 in N requests returns
                # to the replica that minted the session, so the predicted failure rate is
                # (N-1)/N. For a stateless server no request depends on any replica, so the
                # prediction is 0.
                predicted = 0.0 if kind == "stateless" else (replicas - 1) / replicas
                summary.update(
                    {
                        "topology": topology,
                        "replicas": replicas,
                        "predicted_failure_rate": round(predicted, 6),
                        "delta_vs_prediction": round(summary["failure_rate"] - predicted, 6),
                        "handshake_requests": len(handshakes),
                        "sessions": SESSIONS_PER_SWEEP,
                    }
                )
                runs.append(summary)
                print(
                    f"      {topology:<14} N={replicas}  observed={summary['failure_rate']:.4f} "
                    f"predicted={predicted:.4f}"
                )
    return {
        "description": (
            "Independent (non-chained) MCP requests issued sequentially through nginx "
            "round-robin. Every failure is therefore attributable to routing alone."
        ),
        "requests_per_session": REQUESTS_PER_SESSION,
        "sessions_per_configuration": SESSIONS_PER_SWEEP,
        "prediction_formula": "(N-1)/N for the session-based server; 0 for the stateless server",
        "runs": runs,
    }


# --------------------------------------------------------------------------------------
# Experiment 2 — a realistic stateful agent flow across all topologies
# --------------------------------------------------------------------------------------

FLOW_LENGTH = 6


async def _run_flow(client) -> list:
    """A realistic six-call agent flow, two calls of which are chained through state."""
    outcomes = []
    outcomes.append(await client.list_tools())
    outcomes.append(await client.call_tool("list_campaigns", {"segment": "enterprise"}))
    outcomes.append(await client.call_tool("get_campaign_metrics", {"campaign_id": "cmp_1002"}))

    opened = await client.call_tool(
        "open_analysis", {"campaign_ids": ["cmp_1000", "cmp_1002", "cmp_1005"], "metric": "roas"}
    )
    outcomes.append(opened)
    ref = None
    if opened.ok and opened.result:
        ref = (opened.result.get("structuredContent") or {}).get("analysis_ref")
    # The call is always issued so that the request count per flow is constant.
    outcomes.append(await client.call_tool("analysis_summary", {"analysis_ref": ref or "ana_missing"}))
    outcomes.append(await client.call_tool("top_channels", {"limit": 3}))
    return outcomes


async def experiment_stateful_flow(flows: int = 30) -> dict:
    print("[2/4] stateful agent flow across topologies")
    per_topology = {}
    async with httpx.AsyncClient(timeout=20) as http:
        for topology, spec in TOPOLOGIES.items():
            outcomes, completed = [], 0
            for i in range(flows):
                client = make_client(topology, http, affinity_key=f"agent-{topology}-{i}")
                await client.open()
                flow = await _run_flow(client)
                outcomes.extend(flow)
                if all(o.ok for o in flow):
                    completed += 1
            summary = summarise(outcomes)
            summary.update(
                {
                    "topology": topology,
                    "label": spec["label"],
                    "flows": flows,
                    "flows_completed": completed,
                    "flow_completion_rate": round(completed / flows, 6),
                    "extra_infra": spec["extra_infra"],
                }
            )
            per_topology[topology] = summary
            print(
                f"      {topology:<25} flow completion={summary['flow_completion_rate']:.2%} "
                f"request failure={summary['failure_rate']:.2%}"
            )
    return {
        "description": (
            f"{flows} runs per topology of a {FLOW_LENGTH}-call agent flow. Calls 4 and 5 are "
            "chained: open_analysis mints a reference that analysis_summary must resolve."
        ),
        "flow": [
            "tools/list",
            "tools/call list_campaigns",
            "tools/call get_campaign_metrics",
            "tools/call open_analysis  (mints cross-call state)",
            "tools/call analysis_summary  (resolves cross-call state)",
            "tools/call top_channels",
        ],
        "topologies": per_topology,
    }


# --------------------------------------------------------------------------------------
# Experiment 3 — latency and throughput
# --------------------------------------------------------------------------------------


async def experiment_latency(per_worker: int = 100) -> dict:
    print("[3/4] latency and throughput")
    results = []
    for topology, spec in TOPOLOGIES.items():
        for concurrency in (1, 8, 32):
            limits = httpx.Limits(max_connections=concurrency * 2, max_keepalive_connections=concurrency * 2)
            async with httpx.AsyncClient(timeout=30, limits=limits) as http:

                async def worker(worker_id: int) -> list:
                    client = make_client(topology, http, affinity_key=f"load-{topology}-{worker_id}")
                    await client.open()
                    out = []
                    for i in range(per_worker):
                        out.append(
                            await client.call_tool(
                                "get_campaign_metrics", {"campaign_id": f"cmp_{1000 + (i % 12)}"}
                            )
                        )
                    return out

                started = time.perf_counter()
                batches = await asyncio.gather(*(worker(w) for w in range(concurrency)))
                elapsed = time.perf_counter() - started

            outcomes = [o for batch in batches for o in batch]
            summary = summarise(outcomes)
            summary.update(
                {
                    "topology": topology,
                    "label": spec["label"],
                    "concurrency": concurrency,
                    "wall_seconds": round(elapsed, 3),
                    "throughput_rps_all": round(len(outcomes) / elapsed, 1),
                    "throughput_rps_successful": round(summary["succeeded"] / elapsed, 1),
                }
            )
            results.append(summary)
            print(
                f"      {topology:<25} c={concurrency:<3} p50={summary['latency_ms']['p50']}ms "
                f"rps_ok={summary['throughput_rps_successful']}"
            )
    return {
        "description": (
            "Repeated tools/call get_campaign_metrics through each topology. Latency "
            "percentiles are computed over successful requests only; the failure rate for "
            "the same run is reported alongside so the two are never read in isolation."
        ),
        "requests_per_worker": per_worker,
        "caveat": (
            "Load generator and all 15 containers share one host, and each replica runs a "
            "single uvicorn worker. At concurrency 32 the load generator itself is a "
            "bottleneck, so absolute throughput is not meaningful there; only the "
            "comparison between topologies at the same concurrency is."
        ),
        "runs": results,
    }


# --------------------------------------------------------------------------------------
# Experiment 4 — kill a replica mid-sequence
# --------------------------------------------------------------------------------------

KILL_TARGETS = {
    "session-rr": "sess2",
    "session-sticky-naive": None,  # resolved dynamically to the replica actually serving the client
    "session-sticky-affinity": None,
    "session-redis": "sr2",
    "stateless-rr": "sl2",
    "stateless-rr-retry": "sl2",
}

REPLICA_TO_SERVICE = {
    "sess-1": "sess1", "sess-2": "sess2", "sess-3": "sess3",
    "sessredis-1": "sr1", "sessredis-2": "sr2", "sessredis-3": "sr3",
    "stateless-1": "sl1", "stateless-2": "sl2", "stateless-3": "sl3",
}


def _docker(action: str, service: str) -> None:
    """Stop or bring back a single replica.

    `up -d --no-recreate` is used to restore a replica rather than `start`, because a
    container that compose has dropped from the project cannot be started — it has to be
    created again. Transient docker failures are retried rather than aborting a run that
    may already be twenty minutes in.
    """
    container = f"{COMPOSE_PROJECT}-{service}-1"
    # Plain `docker` rather than `docker compose`: compose re-reads and validates the whole
    # 15-service project on every invocation, which on a loaded host costs minutes across
    # the number of stop/start cycles this experiment performs.
    fast = ["docker", "stop", "-t", "2", container] if action == "stop" else ["docker", "start", container]
    # Fallback recreates the container if compose has dropped it from the project entirely.
    slow = (
        ["docker", "compose", "-p", COMPOSE_PROJECT, "stop", "-t", "2", service]
        if action == "stop"
        else ["docker", "compose", "-p", COMPOSE_PROJECT, "up", "-d", "--no-recreate", service]
    )

    last = None
    for attempt, argv in enumerate((fast, slow, slow)):
        result = subprocess.run(argv, cwd=ROOT, capture_output=True, text=True)
        if result.returncode == 0:
            return
        last = (result.stderr or result.stdout).strip()
        time.sleep(1 + attempt)
    print(f"      WARNING: `{action} {service}` failed after 3 attempts: {last}")


# A restarted replica is not immediately back in rotation: nginx keeps a failed upstream
# marked down for `fail_timeout` (10s by default). Starting the next trial before the
# rotation is whole again silently measures a degraded topology, so each trial waits until
# it has actually observed every replica serving traffic. These ports are plain round-robin
# over the same backend set the topology uses, so probing them exercises every replica.
PROBE_PORTS = {
    "session-rr": 8103,
    "session-sticky-naive": 8103,
    "session-sticky-affinity": 8103,
    "session-redis": 8303,
    "stateless-rr": 8203,
    "stateless-rr-retry": 8203,
}


async def _await_full_rotation(http, topology: str, expected: int, timeout: float = 45.0) -> bool:
    """Poll until every replica behind `topology` has answered at least once."""
    port = PROBE_PORTS[topology]
    url = f"http://127.0.0.1:{port}/mcp"
    deadline = time.monotonic() + timeout
    seen: set[str] = set()
    while time.monotonic() < deadline:
        for _ in range(expected * 2):
            try:
                # Any POST works as a probe: even a rejected one carries X-Replica-Id.
                response = await http.post(
                    url, json={"jsonrpc": "2.0", "id": 0, "method": "tools/list", "params": {}}
                )
                replica = response.headers.get("x-replica-id")
                if replica:
                    seen.add(replica)
            except Exception:  # noqa: BLE001 — a dead upstream is exactly what is being waited out
                pass
        if len(seen) >= expected:
            return True
        seen.clear()
        await asyncio.sleep(1.0)
    print(f"      WARNING: {topology} rotation incomplete after {timeout}s (saw {len(seen)}/{expected})")
    return False


def spec_replicas(topology: str) -> int:
    return {**TOPOLOGIES, **KILL_ONLY_TOPOLOGIES}[topology]["replicas"]


async def _one_kill_trial(http, topology: str, trial: int, before: int, after: int) -> dict:
    # Never begin a trial against a topology that has not fully recovered from the last one.
    await _await_full_rotation(http, topology, spec_replicas(topology))
    client = make_client(topology, http, affinity_key=f"kill-{topology}-{trial}")
    await client.open()
    timeline = []

    for i in range(before):
        o = await client.call_tool("list_campaigns", {"status": "active"})
        timeline.append({"i": i, "phase": "before", "ok": o.ok, "replica": o.replica,
                         "category": o.category, "detail": (o.detail or "")[:160] or None})

    # Choose the replica whose loss should actually hurt this topology.
    target = KILL_TARGETS[topology]
    init_replica = getattr(client, "init_replica", None)
    if topology in ("session-sticky-naive", "session-sticky-affinity"):
        # Stop the replica that is actually serving this client, which for the naive
        # variant is the hashed node rather than the one that minted the session.
        serving = [t["replica"] for t in timeline if t["replica"]]
        chosen = collections.Counter(serving).most_common(1)[0][0] if serving else init_replica
        target = REPLICA_TO_SERVICE.get(chosen or "sess-2", "sess2")

    _docker("stop", target)
    await asyncio.sleep(1.0)

    for i in range(after):
        o = await client.call_tool("list_campaigns", {"status": "active"})
        timeline.append({"i": before + i, "phase": "after", "ok": o.ok, "replica": o.replica,
                         "category": o.category, "detail": (o.detail or "")[:160] or None})

    _docker("start", target)
    # Wait for the replica to be genuinely back in rotation before the next trial begins,
    # rather than assuming a fixed sleep is enough.
    await _await_full_rotation(http, topology, spec_replicas(topology))
    return {"trial": trial, "killed_service": target, "timeline": timeline}


async def experiment_replica_kill(before: int = 15, after: int = 45, trials: int = 5) -> dict:
    print(f"[4/4] replica-kill mid-sequence ({trials} trials per topology)")
    per_topology = {}
    all_topologies = {**TOPOLOGIES, **KILL_ONLY_TOPOLOGIES}
    async with httpx.AsyncClient(timeout=20) as http:
        for topology, spec in all_topologies.items():
            runs = [await _one_kill_trial(http, topology, t, before, after) for t in range(trials)]

            def phase_rows(phase: str) -> list:
                return [row for r in runs for row in r["timeline"] if row["phase"] == phase]

            b, a = phase_rows("before"), phase_rows("after")
            b_fail = sum(1 for t in b if not t["ok"])
            a_fail = sum(1 for t in a if not t["ok"])
            per_trial_after = [
                round(sum(1 for t in r["timeline"] if t["phase"] == "after" and not t["ok"]) / after, 6)
                for r in runs
            ]
            per_topology[topology] = {
                "topology": topology,
                "label": spec["label"],
                "trials": trials,
                "killed_services": sorted({r["killed_service"] for r in runs}),
                "before": {
                    "requests": len(b),
                    "failures": b_fail,
                    "failure_rate": round(b_fail / len(b), 6) if b else None,
                },
                "after": {
                    "requests": len(a),
                    "failures": a_fail,
                    "failure_rate": round(a_fail / len(a), 6) if a else None,
                    "per_trial_failure_rate": per_trial_after,
                    "error_taxonomy": dict(collections.Counter(t["category"] for t in a if not t["ok"])),
                },
                # The first trial's full timeline is kept so the site can draw a real trace.
                "example_timeline": runs[0]["timeline"],
                "example_killed_service": runs[0]["killed_service"],
            }
            print(
                f"      {topology:<25} before={per_topology[topology]['before']['failure_rate']:.2%} "
                f"after={per_topology[topology]['after']['failure_rate']:.2%} "
                f"per-trial={per_trial_after}"
            )
    return {
        "description": (
            "A single client runs a long sequence of tool calls; one replica is stopped "
            "with `docker compose stop` partway through and restarted at the end. For the "
            "sticky topologies the replica actually serving the client is the one stopped, "
            "since that is the failure that matters. Repeated over several trials because "
            "the immediate post-kill blip is a connection-reset race, not a fixed rate."
        ),
        "requests_before_kill": before,
        "requests_after_kill": after,
        "trials_per_topology": trials,
        "topologies": per_topology,
    }


# --------------------------------------------------------------------------------------


async def main() -> None:
    # Allow re-running a subset, so a transient docker hiccup does not force a full redo.
    only = set(sys.argv[1:]) or {"sweep", "flow", "latency", "kill"}
    meta = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "host": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "cpu_count": __import__("os").cpu_count(),
        },
        "load_balancer": "nginx 1.27-alpine, default round-robin, keepalive 32, proxy_connect_timeout 2s, upstreams pinned to static container addresses",
        "server": "python 3.11 + uvicorn 0.35 bare ASGI app, 1 worker per replica",
        "note": "All topologies run on one host under docker compose, so absolute latency "
                "is far lower than a real network deployment. Relative comparisons are the point.",
    }
    written = []
    # Only refresh the run metadata on a full pass, so its timestamp never claims to
    # describe artifacts that were produced by an earlier run.
    if len(only) == 4:
        (RESULTS / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")
        written.append("meta")
    if "sweep" in only:
        sweep = await experiment_failure_rate_sweep()
        (RESULTS / "failure_rate_sweep.json").write_text(json.dumps(sweep, indent=2) + "\n")
        written.append("failure_rate_sweep")

    if "flow" in only:
        flow = await experiment_stateful_flow()
        (RESULTS / "stateful_flow.json").write_text(json.dumps(flow, indent=2) + "\n")
        written.append("stateful_flow")

    if "latency" in only:
        latency = await experiment_latency()
        (RESULTS / "latency.json").write_text(json.dumps(latency, indent=2) + "\n")
        written.append("latency")

    if "kill" in only:
        kill = await experiment_replica_kill()
        (RESULTS / "replica_kill.json").write_text(json.dumps(kill, indent=2) + "\n")
        written.append("replica_kill")

    print("\nWrote " + ", ".join(f"results/{name}.json" for name in written))


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
