"""Drive the MCP server with a real LLM, through the round-robin load balancer.

The model is given the tool list fetched live from the server via `tools/list`, then
issues real tool calls which are executed against the load balancer. The same task is
run twice: once against the stateless (2026-07-28) deployment and once against the
session-based deployment behind the same plain round-robin balancer.

Provider note: this environment has no OpenAI and no Anthropic key, and the Google AI
Studio key returned `RESOURCE_EXHAUSTED` ("prepayment credits are depleted") for every
Gemini model at the time of the run, so Moonshot's Kimi K3 drove the recorded run over
the OpenAI-compatible chat-completions API. `--provider gemini` still works if that key
has credit.

Usage:  python -m bench.llm_run [--provider kimi|gemini]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from pathlib import Path

import httpx

from .client import TOPOLOGIES, make_client

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "results"

PROVIDERS = {
    "kimi": {
        # kimi-k2.7-code rather than kimi-k3: k3 emits very large reasoning bursts, and this
        # run only needs a model that can pick tools correctly and summarise the results.
        "base_url": "https://api.moonshot.ai/v1/chat/completions",
        "model": os.environ.get("KIMI_MODEL", "kimi-k2.7-code"),
        "key_env": "MOONSHOT_API_KEY",
        # Moonshot models reject any temperature other than 1, so it is left unset.
        "max_tokens": 1200,
    },
    "gemini": {
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "model": os.environ.get("GEMINI_MODEL", "gemini-3.6-flash"),
        "key_env": "GEMINI_API_KEY",
        "temperature": 0.2,
        # Gemini 3.x spends tokens on reasoning before emitting a tool call, so a tight
        # cap returns an empty message with finish_reason "length".
        "max_tokens": 2500,
    },
}

SYSTEM = (
    "You are a marketing analyst for a B2B SaaS company. You have MCP tools for campaign "
    "analytics. Call them to get real numbers; never invent figures. When a tool call fails, "
    "report the failure honestly rather than guessing the answer."
)

TASK = (
    "For June 2026 (2026-06-01 to 2026-06-30): which acquisition channel delivered the best "
    "ROAS, and among the enterprise-segment campaigns, which one performed best on ROAS? "
    "Use open_analysis followed by analysis_summary to produce the enterprise ranking rather "
    "than comparing campaigns by hand. Finish with a short recommendation on where to move "
    "budget."
)


# Token usage accumulated across every model call, so the run's cost is auditable rather
# than inferred from an account balance that other work also draws on.
USAGE: dict[str, int] = {}


def to_openai_tools(mcp_tools: list[dict]) -> list[dict]:
    """MCP tool definitions map onto OpenAI-style function tools almost verbatim."""
    return [
        {
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool.get("description", ""),
                "parameters": tool.get("inputSchema") or {"type": "object", "properties": {}},
            },
        }
        for tool in mcp_tools
    ]


async def _chat(http: httpx.AsyncClient, provider: dict, messages: list, tools: list) -> dict:
    payload = {
        "model": provider["model"],
        "messages": messages,
        "tools": tools,
        "max_tokens": provider.get("max_tokens", 1500),
    }
    # kimi-k3 rejects any temperature other than 1, so it is simply left at the default.
    if provider.get("temperature") is not None:
        payload["temperature"] = provider["temperature"]
    headers = {"Authorization": f"Bearer {os.environ[provider['key_env']]}"}
    last = None
    for attempt in range(4):
        response = await http.post(provider["base_url"], json=payload, headers=headers, timeout=240)
        if response.status_code == 200:
            data = response.json()
            usage = data.get("usage") or {}
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                USAGE[key] = USAGE.get(key, 0) + int(usage.get(key) or 0)
            USAGE["requests"] = USAGE.get("requests", 0) + 1
            return data
        last = f"HTTP {response.status_code}: {response.text[:300]}"
        if response.status_code in (429, 500, 502, 503, 504):
            await asyncio.sleep(5 * (2**attempt))
            continue
        break
    raise RuntimeError(f"{provider['model']} failed: {last}")


def _truncate(payload: dict, limit: int = 6000) -> dict:
    text = json.dumps(payload)
    if len(text) <= limit:
        return payload
    if isinstance(payload.get("campaigns"), list):
        trimmed = dict(payload)
        trimmed["campaigns"] = payload["campaigns"][:8]
        trimmed["_note"] = "truncated for context"
        return trimmed
    return {"_truncated": text[:limit]}


async def run_against(
    topology: str,
    provider: dict,
    max_turns: int = 8,
    task: str | None = None,
    episode: int = 0,
) -> dict:
    spec = TOPOLOGIES[topology]
    task = task or TASK
    tool_calls: list[dict] = []
    transcript: list[dict] = []
    started = time.time()

    async with httpx.AsyncClient(timeout=60) as mcp_http:
        client = make_client(topology, mcp_http, affinity_key=f"llm-{topology}-{episode}")
        await client.open()

        # Tool discovery is itself an MCP request and can be rejected by routing, so a real
        # client has to retry it. Every attempt is recorded, because "the agent could not
        # even list the tools" is part of what a session-based deployment costs.
        discovery: list[dict] = []
        listing = None
        for attempt in range(6):
            listing = await client.list_tools()
            discovery.append({
                "attempt": attempt,
                "tool": "tools/list",
                "ok": listing.ok,
                "status": listing.status,
                "served_by_replica": listing.replica,
                "category": listing.category,
                "latency_ms": round(listing.latency_ms, 2),
            })
            if listing.ok:
                break

        if not listing.ok:
            return {
                "topology": topology,
                "label": spec["label"],
                "fatal": f"tools/list failed after {len(discovery)} attempts: {listing.category}",
                "discovery_attempts": discovery,
                "tool_calls": [], "tool_call_count": 0, "tool_calls_succeeded": 0,
                "replicas_used": [], "transcript": [], "final_answer": None,
                "completed_task": False, "task": task,
            }
        mcp_tools = (listing.result or {}).get("tools", [])
        transcript.append({"role": "system", "note": f"loaded {len(mcp_tools)} tools via tools/list "
                                                     f"(served by {listing.replica})"})
        openai_tools = to_openai_tools(mcp_tools)

        messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": task}]
        final_answer = None

        async with httpx.AsyncClient() as llm_http:
            for turn in range(max_turns):
                data = await _chat(llm_http, provider, messages, openai_tools)
                choice = (data.get("choices") or [{}])[0]
                message = choice.get("message") or {}
                calls = message.get("tool_calls") or []
                content = (message.get("content") or "").strip()

                messages.append({
                    "role": "assistant",
                    "content": message.get("content") or "",
                    **({"tool_calls": calls} if calls else {}),
                })
                if content:
                    transcript.append({"role": "assistant", "turn": turn, "text": content})

                if not calls:
                    final_answer = content or None
                    break

                for call in calls:
                    fn = call.get("function") or {}
                    name = fn.get("name")
                    try:
                        args = json.loads(fn.get("arguments") or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    outcome = await client.call_tool(name, args)
                    record = {
                        "turn": turn,
                        "tool": name,
                        "arguments": args,
                        "ok": outcome.ok,
                        "status": outcome.status,
                        "served_by_replica": outcome.replica,
                        "category": outcome.category,
                        "latency_ms": round(outcome.latency_ms, 2),
                    }
                    if outcome.ok:
                        payload = (outcome.result or {}).get("structuredContent") or {}
                    else:
                        payload = {
                            "error": outcome.detail or outcome.category,
                            "note": "This MCP request failed at the transport layer.",
                        }
                        record["error_detail"] = outcome.detail
                    tool_calls.append(record)
                    messages.append({
                        "role": "tool",
                        "tool_call_id": call.get("id"),
                        "content": json.dumps(_truncate(payload)),
                    })

    ok_calls = sum(1 for c in tool_calls if c["ok"])
    return {
        "discovery_attempts": discovery,
        "topology": topology,
        "label": spec["label"],
        "task": task,
        "elapsed_seconds": round(time.time() - started, 2),
        "tool_calls": tool_calls,
        "tool_call_count": len(tool_calls),
        "tool_calls_succeeded": ok_calls,
        "tool_call_failure_rate": round(1 - ok_calls / len(tool_calls), 4) if tool_calls else None,
        "replicas_used": sorted({c["served_by_replica"] for c in tool_calls if c["served_by_replica"]}),
        "transcript": transcript,
        "final_answer": final_answer,
        "completed_task": bool(final_answer),
    }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", choices=sorted(PROVIDERS), default="kimi")
    args = parser.parse_args()
    provider = PROVIDERS[args.provider]

    if not os.environ.get(provider["key_env"]):
        raise SystemExit(f"{provider['key_env']} is not set")

    out = {
        "description": (
            "A real LLM performing a genuine analyst task by calling the MCP tools through "
            "the same plain round-robin nginx load balancer, once per topology. These tool "
            "calls were chosen by the model, not scripted."
        ),
        "provider": args.provider,
        "model": provider["model"],
        "provider_note": (
            "No OpenAI or Anthropic key exists in this environment, and the Google AI Studio "
            "key returned RESOURCE_EXHAUSTED ('prepayment credits are depleted') for every "
            "Gemini model at run time. Moonshot's Kimi was therefore the only provider "
            "available, and this run was kept deliberately short — the protocol results come "
            "from synthetic load, so the model only has to prove that a real agent can drive "
            "these tools through the load balancer."
        ),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "runs": {},
        "token_usage": USAGE,
    }
    for topology in ("stateless-rr", "session-rr"):
        print(f"  running {provider['model']} against {topology} ...")
        result = await run_against(topology, provider)
        out["runs"][topology] = result
        print(f"    tool calls: {result['tool_call_count']} "
              f"succeeded: {result['tool_calls_succeeded']} "
              f"completed: {result['completed_task']}")

    (RESULTS / "llm_run.json").write_text(json.dumps(out, indent=2) + "\n")
    print(f"  token usage: {USAGE}")
    print("Wrote results/llm_run.json")


if __name__ == "__main__":
    asyncio.run(main())
