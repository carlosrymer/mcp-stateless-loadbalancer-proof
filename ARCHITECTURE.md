# Architecture — mcp-stateless-loadbalancer-proof

## Overview

This repo is a controlled experiment, not a product. It implements **one** MCP tool surface —
a campaign-analytics toolset for a B2B SaaS marketing team — against **two** protocol
revisions, deploys both behind **the same** nginx round-robin load balancer, and measures the
difference.

The whole design is organised around removing confounds, so that any difference in the results
is attributable to the protocol and nothing else:

- One codebase serves all three server modes; the mode is chosen by the `MODE` environment
  variable. Tool logic is literally the same function calls.
- The dataset is generated deterministically from a fixed seed, so all replicas produce
  byte-identical numbers. A request that lands on replica 3 instead of replica 1 can never
  return different data.
- The servers are bare ASGI applications on uvicorn — no web framework in the request path
  that could add its own latency or its own session handling.
- One nginx instance hosts every topology on a different port, so the balancer build, tuning
  and host are identical across the comparison.
- The benchmark clients for both revisions share one request/response/classification code
  path, so error taxonomy and latency are measured the same way on both sides.

## System diagram

```mermaid
flowchart LR
    subgraph drivers["Drivers"]
        BENCH["bench.run_all<br/>synthetic load"]
        LLM["bench.llm_batch<br/>Gemini, 8 agent episodes<br/>per topology"]
    end

    subgraph lb["nginx 1.27 — one container, one port per topology"]
        RR8103[":8103 round-robin"]
        RR8203[":8203 round-robin"]
        RR8206[":8206 round-robin + POST retry"]
        H8403[":8403 hash Mcp-Session-Id"]
        H8404[":8404 hash X-Client-Instance"]
        RR8303[":8303 round-robin"]
    end

    subgraph A["A · MODE=session (2025-11-25)"]
        S1["sess1<br/>in-memory sessions"]
        S2["sess2"]
        S3["sess3"]
    end

    subgraph B["B · MODE=stateless (2026-07-28)"]
        L1["sl1<br/>no server state"]
        L2["sl2"]
        L3["sl3"]
    end

    subgraph C["A3 · MODE=session_redis"]
        R1["sr1"]
        R2["sr2"]
        R3["sr3"]
        RED[("Redis 7")]
    end

    BENCH --> lb
    LLM --> lb
    RR8103 --> S1 & S2 & S3
    H8403 --> S1 & S2 & S3
    H8404 --> S1 & S2 & S3
    RR8203 --> L1 & L2 & L3
    RR8206 --> L1 & L2 & L3
    RR8303 --> R1 & R2 & R3
    R1 & R2 & R3 --> RED

    lb -.->|"results/*.json"| SITE["Static site<br/>GitHub Pages"]
```

Replica counts 2 through 5 are additionally exposed on ports `8102`–`8105` (session) and
`8202`–`8205` (stateless) by declaring upstreams over different subsets of five running
replicas. This lets the failure-rate sweep vary N without restarting anything, which keeps the
sweep a single continuous measurement.

## Components

| Component | Responsibility | Tech |
|---|---|---|
| `server/app.py` | Both protocol revisions behind one dispatch: 2026-07-28 header validation, `server/discover`, `tools/list`, `tools/call`; and the 2025-11-25 `initialize` + `Mcp-Session-Id` path | Python 3.11, bare ASGI, uvicorn 0.35 |
| `server/tools.py` | The five-tool campaign-analytics surface, identical in every mode | Python |
| `server/dataset.py` | Seeded, deterministic campaign dataset with plausible B2B SaaS economics | Python, `hashlib` + `random.Random` |
| `server/handles.py` | HMAC-authenticated, self-contained state handles — the 2026-07-28 replacement for session state | Python `hmac`/`base64` |
| `nginx/nginx.conf` | Every load-balancing topology: plain round-robin, two consistent-hash variants, and a POST-retry variant | nginx 1.27-alpine |
| `docker-compose.yml` | 15 containers: 5 session replicas, 5 stateless replicas, 3 session+Redis replicas, Redis, nginx | Docker Compose |
| `bench/client.py` | Hand-written MCP clients for both revisions plus the shared error taxonomy | Python, httpx |
| `bench/run_all.py` | The four synthetic experiments; writes `results/*.json` | Python, asyncio |
| `bench/llm_run.py` | One real agent episode: model chooses tool calls, executed through the balancer | Gemini 3.6 Flash / Kimi, OpenAI-compatible APIs |
| `bench/llm_batch.py` | Repeats episodes per topology and aggregates the live failure rate for comparison against `(N-1)/N` | Python, asyncio |
| `bench/verify_artifacts.py` | Checks every committed artifact against what the site expects before publishing | Python |
| `site/index.html` | Static, dependency-free presentation of the artifacts | HTML + hand-rolled SVG |

## Data flow

**A stateless request (2026-07-28).** The client builds a JSON-RPC request whose `params._meta`
carries `io.modelcontextprotocol/protocolVersion`, `clientInfo` and `clientCapabilities`, then
mirrors the routing metadata into `MCP-Protocol-Version`, `Mcp-Method` and — for `tools/call` —
`Mcp-Name`. nginx forwards it to whichever replica is next in the round-robin rotation. The
replica validates each header against the body, rejecting any disagreement with
`-32020 HeaderMismatch` and an unsupported version with `-32022`, then executes the tool and
returns a result carrying `resultType: "complete"`, `ttlMs`/`cacheScope` on list results, and
`io.modelcontextprotocol/serverInfo` in `_meta`. Nothing is retained.

**Cross-call state without a session.** `open_analysis` serialises its payload, signs it with
an HMAC over a shared secret, and returns it as an opaque `anl_…` handle. `analysis_summary`
verifies the signature and decodes the payload. Because the state travels inside the handle,
the replica that resolves a handle is usually not the one that minted it — and does not need
to be. No Redis, no sticky routing, no shared filesystem.

**A session request (2025-11-25).** The client POSTs `initialize`; whichever replica answers
mints a session id, stores it in that process's memory, and returns it in `Mcp-Session-Id`.
Every later request carries the header. A replica that receives an unknown session id answers
`404` with `-32001` and `reason: "session_not_found"`. If the session exists but the requested
analysis was created elsewhere, it answers `reason: "session_state_unavailable"` — a second,
distinct failure mode that only appears on chained calls.

**Measurement.** Every response carries an `X-Replica-Id` header, so the harness records which
replica served each request. That is what makes the round-robin distribution independently
verifiable rather than assumed, and it is what lets the replica-kill traces name the node that
served each call.

**Publication.** `bench/run_all.py` and `bench/llm_run.py` write JSON into `results/`. The
GitHub Actions workflow copies those files into `site/data/` at build time and uploads `site/`
as the Pages artifact. `results/` is the single source of truth; the site never contains
numbers that are not in a committed artifact.

## Deployment

The site is static and served by **GitHub Pages from the `docs/` folder on `main`**, which holds the
built site at its root: `index.html` plus a `data/` copy of every artifact in `results/`.
`main` holds the source, the compose topology and the authoritative `results/*.json`;
`./publish-site-data.sh` performs the copy.

I would normally have done this with GitHub Actions, and the workflow I would have used is
committed at `deploy/github-pages-workflow.yml` — deliberately outside `.github/workflows/`,
so it is inert. The credential available to me had `repo` scope but not `workflow` scope, so
GitHub rejects any push touching `.github/workflows/**`, and the REST API sat behind a proxy
that blocks the `/repos/*/pages` endpoints. Branch publishing needs neither. `deploy/README.md`
documents both paths.

The experiment itself is not deployed — it runs locally under Docker Compose and produces the
artifacts the site reads. That is deliberate: the whole point is a controlled measurement on a
known topology, which is not something a public demo endpoint could honestly reproduce.

## Tech choices & rationale

**Why hand-written MCP clients and servers instead of an SDK.** The experiment compares two
protocol revisions, and an SDK would have made its own choices about retries, connection
reuse, session handling and fallback — exactly the behaviours under test. Writing both sides
by hand means every byte on the wire is deliberate, and both revisions are exercised through
one code path so the comparison is fair. It also forced me to read the transport spec closely
enough to implement header validation, which is where the `Mcp-Method`/`Mcp-Name` requirement
became concrete rather than a bullet point.

**Why a bare ASGI app.** A framework would add middleware to the request path and its own
session abstractions. At single-digit-millisecond latencies that overhead is a meaningful
fraction of the measurement.

**Why a seeded deterministic dataset.** Without it, "the answer changed when the request hit a
different replica" would be ambiguous between a protocol effect and a data effect.

**Why five topologies instead of two.** Two would answer "is stateless better" with a result
nobody could act on. The interesting question is what the workarounds actually cost, so the
sticky and shared-store variants are measured with the same rigour as the primary comparison —
and that is what surfaced the finding that the obvious sticky config does not work at all.

**Where the technology needed a human assist.** The specification is unambiguous about *what*
changed, but the deployment consequences are left to the reader, and two of them bit me. The
`hash $http_mcp_session_id` config looks correct and is not, because the handshake request has
no session id to hash — I only found that by looking at which replica served each request. And
because every MCP message is a POST, nginx silently declines to retry it against a healthy
upstream when a replica dies, which makes even the stateless deployment briefly blip on a
replica loss until `non_idempotent` is added. A third surfaced later: once replicas had pinned
addresses, a stopped replica's address stopped answering rather than refusing connections, and
nginx's default `proxy_connect_timeout` of 60 seconds meant the balancer sat on a dead backend
for a full minute before giving up. `proxy_connect_timeout 2s` fixed it. None of the three is a
protocol defect; all three are the kind of thing that only shows up when you actually run it.

**The bug that nearly produced a wrong answer.** The replica-kill experiment stops and starts
containers repeatedly, and my first version let Docker assign addresses freely. nginx resolves
an upstream host exactly once, when it loads its configuration, and then keeps using that
address forever. After enough restarts, an address nginx still had cached for a *session*
replica had been handed to a *stateless* replica, and the balancer was quietly routing session
traffic to a server that had never heard of sessions. The symptom was a pre-kill failure rate
of 80% where the topology can only produce 66.7%, and I caught it only because every response
carries `X-Replica-Id` and a probe of the session port came back naming a stateless replica.
Every container now has a pinned address and nginx points at addresses rather than names. The
general lesson is worth stating plainly: a load balancer that resolves upstream names once at
startup will happily keep sending traffic to whatever now owns that address, and an experiment
that restarts backends will measure DNS drift instead of the thing it meant to measure.

**Where the framing I started with was wrong.** I began describing the extension system as
`ext-*`. That is the GitHub repository convention (`ext-auth`, `ext-apps`,
`experimental-ext-*`); protocol-level extension identifiers are reverse-DNS
`{vendor-prefix}/{extension-name}`, e.g. `io.modelcontextprotocol/tasks`. The write-up was
corrected against the spec rather than shipped as first drafted.

## Known limitations / tradeoffs

- **Single host.** The load generator, nginx, Redis and all 15 replicas share one machine, so
  absolute latency and throughput are far better than any real network deployment and are
  bounded by the host. Only same-concurrency comparisons between topologies are meaningful.
  At concurrency 32 the Python load generator is itself the bottleneck; the artifact records
  that caveat alongside the numbers.
- **The failure-rate result does not share those limits.** It is decided by routing, not by
  performance, which is why it reproduces exactly across runs and machines.
- **One worker per replica.** Real deployments run multiple workers per instance, which would
  change throughput but not the routing behaviour under test.
- **Sessions are in-process, not persisted.** That is what the 2025-11-25 revision permits and
  what most implementations did, and it is precisely the property the shared-store topology
  exists to contrast against.
- **The LLM run is a single conversation per topology**, not a statistical sample. It is
  included as evidence that the tools work end to end under a real model, not as a benchmark;
  the rates and distributions all come from the labelled synthetic runs.
- **No TLS, no auth.** The authorization changes in this revision (Client ID Metadata
  Documents, the `iss` parameter, DCR deprecation) are real and consequential, but out of
  scope for a load-balancing experiment.
- **Only Streamable HTTP.** stdio is unaffected by the load-balancing question.
