"""Sanity-check the committed artifacts against what the static site expects.

Run after `bench.run_all` / `bench.llm_run` so a broken or partial artifact is caught
before it is published rather than showing up as an empty section on the site.

Usage:  python -m bench.verify_artifacts
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

RESULTS = Path(__file__).resolve().parent.parent / "results"

SITE_TOPOLOGIES = [
    "session-rr",
    "session-sticky-naive",
    "session-sticky-affinity",
    "session-redis",
    "stateless-rr",
]

problems: list[str] = []
notes: list[str] = []


def load(name: str) -> dict | None:
    path = RESULTS / f"{name}.json"
    if not path.exists():
        problems.append(f"{name}.json is missing")
        return None
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        problems.append(f"{name}.json is not valid JSON: {exc}")
        return None


def require(condition: bool, message: str) -> None:
    if not condition:
        problems.append(message)


def main() -> int:
    sweep = load("failure_rate_sweep")
    if sweep:
        require(len(sweep["runs"]) == 8, "failure_rate_sweep should hold 8 runs (2 topologies x 4 replica counts)")
        for run in sweep["runs"]:
            for key in ("topology", "replicas", "failure_rate", "predicted_failure_rate",
                        "requests", "failed", "replica_distribution"):
                require(key in run, f"sweep run missing {key}")
            delta = abs(run["failure_rate"] - run["predicted_failure_rate"])
            require(delta < 0.01, f"sweep {run['topology']} N={run['replicas']} deviates "
                                  f"{delta:.4f} from prediction")
            spread = list(run["replica_distribution"].values())
            require(len(spread) == run["replicas"],
                    f"sweep {run['topology']} N={run['replicas']} only reached "
                    f"{len(spread)} of {run['replicas']} replicas")
            if spread:
                require(max(spread) - min(spread) <= max(spread) * 0.02,
                        f"sweep {run['topology']} N={run['replicas']} round-robin was uneven: {spread}")
        notes.append(f"sweep: {len(sweep['runs'])} runs, all within 1pp of prediction, distribution even")

    flow = load("stateful_flow")
    if flow:
        for topo in SITE_TOPOLOGIES:
            require(topo in flow["topologies"], f"stateful_flow missing topology {topo}")
        for topo, row in flow["topologies"].items():
            for key in ("label", "flow_completion_rate", "failure_rate", "error_taxonomy", "extra_infra"):
                require(key in row, f"stateful_flow {topo} missing {key}")
        require(flow["topologies"]["stateless-rr"]["flow_completion_rate"] == 1.0,
                "stateless-rr should complete every agent flow")
        notes.append("stateful_flow: all five topologies present")

    latency = load("latency")
    if latency:
        require("caveat" in latency, "latency artifact should carry its single-host caveat")
        concs = sorted({r["concurrency"] for r in latency["runs"]})
        require(concs == [1, 8, 32], f"unexpected concurrency levels {concs}")
        for run in latency["runs"]:
            for key in ("topology", "latency_ms", "throughput_rps_successful", "failure_rate"):
                require(key in run, f"latency run missing {key}")
        notes.append(f"latency: {len(latency['runs'])} runs across concurrency {concs}")

    kill = load("replica_kill")
    if kill:
        for topo, row in kill["topologies"].items():
            for key in ("before", "after", "example_timeline", "example_killed_service", "trials"):
                require(key in row, f"replica_kill {topo} missing {key}")
            require(len(row["example_timeline"]) ==
                    kill["requests_before_kill"] + kill["requests_after_kill"],
                    f"replica_kill {topo} timeline length does not match the configured phases")
            require("per_trial_failure_rate" in row["after"],
                    f"replica_kill {topo} missing per-trial breakdown")
        require(kill["topologies"]["session-redis"]["after"]["failure_rate"] == 0.0,
                "a shared session store should survive losing a replica")
        notes.append(f"replica_kill: {len(kill['topologies'])} topologies x "
                     f"{kill['trials_per_topology']} trials")

    llm = load("llm_batch")
    if llm:
        for topo in ("stateless-rr", "session-rr"):
            require(topo in llm["topologies"], f"llm_batch missing {topo}")
        sl = llm["topologies"].get("stateless-rr") or {}
        se = llm["topologies"].get("session-rr") or {}
        for row, name in ((sl, "stateless-rr"), (se, "session-rr")):
            for key in ("observed_failure_rate", "predicted_failure_rate", "mcp_request_attempts",
                        "mcp_requests_succeeded", "error_taxonomy", "episodes"):
                require(key in row, f"llm_batch {name} missing {key}")
        require(sl.get("mcp_request_attempts", 0) >= 10,
                "the stateless batch made too few live MCP requests to mean anything")
        require(sl.get("observed_failure_rate") == 0.0,
                "the stateless batch should have lost no live requests")
        require(sl.get("episodes_with_answer", 0) >= 1,
                "no stateless episode produced an answer")
        require(sl.get("example_run") is not None, "llm_batch has no example transcript to render")
        if se.get("observed_failure_rate") is not None:
            gap = abs(se["observed_failure_rate"] - se["predicted_failure_rate"])
            notes.append(f"llm_batch: live session-rr {se['observed_failure_rate']:.4f} vs "
                         f"predicted {se['predicted_failure_rate']:.4f} (gap {gap:.4f}) over "
                         f"{se['mcp_request_attempts']} live requests")
        notes.append(f"llm_batch: {llm['model']}, stateless "
                     f"{sl.get('mcp_requests_succeeded')}/{sl.get('mcp_request_attempts')} live requests ok")

    meta = load("meta")
    if meta:
        require("generated_at" in meta, "meta.json missing generated_at")

    for note in notes:
        print(f"  ok   {note}")
    for problem in problems:
        print(f"  FAIL {problem}")
    if problems:
        print(f"\n{len(problems)} problem(s) found.")
        return 1
    print("\nAll artifacts present and internally consistent.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
