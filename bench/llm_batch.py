"""Run a batch of real model-driven agent episodes through the load balancer.

`bench.llm_run` proves that a real model *can* drive these tools through the balancer.
This module answers a sharper question: when a real agent works against a session-based
server behind plain round-robin, does it experience the failure rate the synthetic
prediction says it should?

Each episode is an independent agent conversation: the model is given the tool list
fetched live via `tools/list` and chooses its own calls, which are executed through nginx.
Every tool-call attempt is recorded, so the live per-attempt failure rate can be compared
directly against the synthetic `(N-1)/N`.

Usage:  python -m bench.llm_batch [--provider gemini|kimi] [--episodes 8]
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import json
import os
import time
from pathlib import Path

from .client import TOPOLOGIES
from .llm_run import PROVIDERS, USAGE, run_against

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "results"

# Varied but equivalent analyst tasks, so episodes are independent rather than the same
# prompt replayed. Each one still forces the chained open_analysis -> analysis_summary path.
TASKS = [
    "For June 2026 (2026-06-01 to 2026-06-30): which acquisition channel delivered the best "
    "ROAS? Then rank the enterprise-segment campaigns on ROAS using open_analysis followed by "
    "analysis_summary. Finish with a one-line budget recommendation.",

    "For May 2026 (2026-05-01 to 2026-05-31): list the active campaigns, report the best "
    "channel by ROAS, and use open_analysis then analysis_summary to rank the mid_market "
    "campaigns by ROAS. End with one sentence on what to cut.",

    "Across the whole dataset: which channel has the worst ROAS? Pull the metrics for the two "
    "worst campaigns on that channel, then use open_analysis and analysis_summary to rank the "
    "enterprise campaigns by cpa_usd. Give one recommendation.",

    "For July 2026 (2026-07-01 to 2026-07-31): report the top three channels by ROAS, then use "
    "open_analysis followed by analysis_summary to rank the paid_search campaigns by "
    "conversions. Close with a one-line takeaway.",
]


async def run_batch(topology: str, provider: dict, episodes: int) -> dict:
    per_episode = []
    attempts: list[dict] = []
    first_transcript = None

    for i in range(episodes):
        task = TASKS[i % len(TASKS)]
        try:
            result = await run_against(topology, provider, task=task, episode=i)
        except Exception as exc:  # noqa: BLE001 — a provider failure must not lose the batch
            per_episode.append({"episode": i, "error": f"{type(exc).__name__}: {exc}"})
            print(f"      episode {i}: FAILED — {exc}")
            continue

        # Every MCP request the client issued counts: tool discovery as well as tool calls.
        calls = (result.get("discovery_attempts") or []) + (result.get("tool_calls") or [])
        attempts.extend(calls)
        ok = sum(1 for c in calls if c["ok"])
        per_episode.append({
            "episode": i,
            "task": task,
            "mcp_request_attempts": len(calls),
            "mcp_requests_succeeded": ok,
            "discovery_attempts": len(result.get("discovery_attempts") or []),
            "distinct_replicas": len(result.get("replicas_used") or []),
            "produced_answer": bool(result.get("final_answer")),
            "gave_up_at_discovery": bool(result.get("fatal")),
            "elapsed_seconds": result.get("elapsed_seconds"),
        })
        if first_transcript is None and result.get("final_answer"):
            first_transcript = result
        print(f"      episode {i}: {ok}/{len(calls)} MCP requests ok, "
              f"answer={'yes' if result.get('final_answer') else 'no'}")

    total = len(attempts)
    ok_total = sum(1 for a in attempts if a["ok"])
    replicas = TOPOLOGIES[topology]["replicas"]
    predicted = 0.0 if topology.startswith("stateless") else (replicas - 1) / replicas
    observed = (total - ok_total) / total if total else None

    return {
        "topology": topology,
        "label": TOPOLOGIES[topology]["label"],
        "replicas": replicas,
        "episodes_requested": episodes,
        "episodes_run": sum(1 for e in per_episode if "error" not in e),
        "episodes_with_answer": sum(1 for e in per_episode if e.get("produced_answer")),
        "mcp_request_attempts": total,
        "mcp_requests_succeeded": ok_total,
        "observed_failure_rate": round(observed, 6) if observed is not None else None,
        "predicted_failure_rate": round(predicted, 6),
        "delta_vs_prediction": round(observed - predicted, 6) if observed is not None else None,
        "error_taxonomy": dict(collections.Counter(a["category"] for a in attempts)),
        "replica_distribution": dict(sorted(collections.Counter(
            a["served_by_replica"] for a in attempts if a["served_by_replica"]).items())),
        "attempts_per_successful_request": round(total / ok_total, 3) if ok_total else None,
        "episodes_that_never_started": sum(1 for e in per_episode if e.get("gave_up_at_discovery")),
        "episodes": per_episode,
        "example_run": first_transcript,
    }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", choices=sorted(PROVIDERS), default="gemini")
    parser.add_argument("--episodes", type=int, default=8)
    args = parser.parse_args()
    provider = PROVIDERS[args.provider]
    if not os.environ.get(provider["key_env"]):
        raise SystemExit(f"{provider['key_env']} is not set")

    out = {
        "description": (
            "Batches of independent, real model-driven agent episodes executed through the "
            "same plain round-robin nginx used for the synthetic experiments. Every tool call "
            "was chosen by the model. The point of this artifact is to check whether the "
            "failure rate a real agent experiences matches the synthetic (N-1)/N prediction."
        ),
        "provider": args.provider,
        "model": provider["model"],
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "episodes_per_topology": args.episodes,
        "measurement_note": (
            "observed_failure_rate counts every tool-call ATTEMPT the model made, so it is "
            "directly comparable to the synthetic per-request failure rate. "
            "attempts_per_successful_request is the agent-level consequence: how many requests "
            "the client had to issue to land one."
        ),
        "topologies": {},
        "token_usage": USAGE,
    }

    for topology in ("stateless-rr", "session-rr"):
        print(f"  batch against {topology} ({args.episodes} episodes) ...")
        out["topologies"][topology] = await run_batch(topology, provider, args.episodes)
        row = out["topologies"][topology]
        print(f"    -> observed {row['observed_failure_rate']} vs predicted "
              f"{row['predicted_failure_rate']} over {row['mcp_request_attempts']} attempts")

    (RESULTS / "llm_batch.json").write_text(json.dumps(out, indent=2) + "\n")
    print(f"  token usage: {USAGE}")
    print("Wrote results/llm_batch.json")


if __name__ == "__main__":
    asyncio.run(main())
