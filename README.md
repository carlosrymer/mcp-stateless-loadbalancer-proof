# mcp-stateless-loadbalancer-proof

**Try it live: [https://carlosrymer.github.io/mcp-stateless-loadbalancer-proof/](https://carlosrymer.github.io/mcp-stateless-loadbalancer-proof/)**

I built one MCP server twice — once against the session-based 2025-11-25 revision, once
against the stateless 2026-07-28 revision — put three replicas of each behind the same
plain round-robin nginx, and measured what actually happens. The session-based server
fails **exactly `(N-1)/N`** of its requests. The stateless one fails **zero**.

## What this showcases

**Technology:** The Model Context Protocol `2026-07-28` specification revision — the release
that removes protocol-level sessions and the `initialize` handshake, making the core protocol
stateless.

The revision's headline consequence is infrastructural rather than model-facing: with the
`Mcp-Session-Id` header and the `initialize`/`notifications/initialized` exchange both gone,
every request is self-describing, so any request can land on any server instance. The claim I
wanted to test is the direct corollary — that a remote MCP server which previously needed
sticky sessions, a shared session store, and session-aware routing can now sit behind a plain
round-robin load balancer with zero affinity.

That claim is easy to assert and easy to measure, so I measured it.

### What the spec actually says

Working from the specification text rather than a summary, the changes that matter for
deployment topology are:

- **Protocol-level sessions are removed.** The `Mcp-Session-Id` header is gone from Streamable
  HTTP, and list endpoints (`tools/list`, `resources/list`, `prompts/list`) no longer vary
  per connection.
- **The handshake is removed.** There is no `initialize` / `notifications/initialized`
  exchange. Each request carries `io.modelcontextprotocol/protocolVersion` and
  `io.modelcontextprotocol/clientCapabilities` in `_meta`; clients SHOULD send
  `io.modelcontextprotocol/clientInfo`, and servers SHOULD return
  `io.modelcontextprotocol/serverInfo`.
- **`server/discover` replaces it.** Servers MUST implement it to advertise supported
  versions, capabilities and identity.
- **Routing metadata is mirrored into HTTP headers.** `Mcp-Method` and `Mcp-Name` are REQUIRED
  on Streamable HTTP POSTs so gateways can route and authorize without parsing the body; a
  header that disagrees with the body is rejected with `-32020 HeaderMismatch`.
- **Cross-call state becomes explicit.** Servers that need it mint a handle from a tool and
  take it back as an ordinary tool argument.
- **Also removed:** the GET SSE endpoint (now `405`), `Last-Event-ID` stream resumability,
  `ping`, `logging/setLevel`, and server-initiated JSON-RPC requests — replaced by the
  Multi Round-Trip Requests pattern, where a server returns an `InputRequiredResult` and the
  client retries the original request with `inputResponses`.

Two smaller pieces I touched on because they shape how servers get written:

- **Tasks** left the core protocol and became the official extension
  `io.modelcontextprotocol/tasks`. The blocking `tasks/result` method is replaced by polling
  via `tasks/get`, `tasks/update` is new for client-to-server input mid-task, `tasks/list` is
  gone, and servers may now return task handles unsolicited. A durable task handle is the
  same idea as the explicit state handle above: an identifier the client carries, not a
  connection the server has to remember.
- **Extensions** are negotiated through an `extensions` field on client and server
  capabilities, and each one is identified by a `{vendor-prefix}/{extension-name}` string.

### A correction I had to make mid-build

I started this with the extension framework described as `ext-*`. That is wrong as a
description of the protocol. `ext-` is the naming convention for the official extension
**repositories** inside the MCP GitHub organization (`ext-auth`, `ext-apps`, and
`experimental-ext-*` for incubating ones). Extension **identifiers** on the wire are
reverse-DNS: `{vendor-prefix}/{extension-name}`, with official extensions using the
`io.modelcontextprotocol` prefix — hence `io.modelcontextprotocol/tasks`. Third-party
extensions are expected to use a reversed domain they own. I corrected the framing rather
than shipping the summary I began with.

### What surprised me

**The failure rate is not approximately `(N-1)/N` — it is exactly `(N-1)/N`.** With strict
round-robin, exactly one request in N returns to the replica that minted the session, so at
three replicas 66.67% of requests fail. Measured over 1,200 requests per configuration, the
observed rate matched the prediction to four decimal places at every replica count from 2 to
5, and nginx distributed requests perfectly evenly across replicas.

**The obvious sticky-session fix does not work.** My first instinct was
`hash $http_mcp_session_id consistent` in nginx. It is broken by construction: the
`initialize` request has no session id yet, so the balancer cannot route it to the node the
hash will later select for that session. The result is not graceful degradation — it converts
a uniform per-request failure rate into whole sessions that fail 100% of the time. A session
works only if its id happens to hash back to the node that minted it, so about `1/N` of
sessions succeed — the *same* aggregate success rate as doing nothing at all, just
redistributed into conversations that either work perfectly or fail on every single call.
Making affinity work at all required a *client-side* change: a stable `X-Client-Instance` key
sent on every request including the handshake. That is a protocol-adjacent contract you now have to
document, version, and enforce, and it is invisible in most "just turn on sticky sessions"
advice.

**The cost of sessions is mostly operational, not latency.** Sticky routing costs no
measurable latency — it was, if anything, marginally the fastest topology, since every client
keeps hitting the same warm replica. The shared Redis store does cost something real and
repeatable: across four repeat runs the shared-store deployment was slower than the stateless
one at concurrency 1 every single time, by between 0.26 ms and 1.0 ms, because every call makes
a round trip to confirm the session still exists. The sign is consistent even though the
magnitude moves around on a shared host, and the gap would widen with real network distance
between the server and the store. But neither workaround is *slow*. Anyone expecting
this migration to make their server faster will be disappointed. What sessions actually cost is
a component to run, a routing policy to maintain, a client contract to honour, and a failure
mode when a node dies.

**Statelessness survives a replica loss cleanly — but only once the balancer is configured
to fail fast.** In the final run, stopping a replica mid-sequence cost the stateless deployment
**zero requests across all five trials**, with and without POST retry, and the shared-Redis
deployment likewise. Session affinity lost **100% of post-kill requests in every trial**,
because the session died with its node. Getting the stateless number to zero, though, took two
nginx settings that are wrong by default. When a replica's address stops answering entirely —
packets dropped rather than refused, which is exactly what happens when a container
disappears — nginx's default `proxy_connect_timeout` is **60 seconds**, so early runs had
clients hanging for a minute waiting for the balancer to notice a dead backend; `2s` fixed
that. And because every MCP message is a POST, nginx will not retry it against a healthy
upstream by default, which is what `proxy_next_upstream error timeout non_idempotent` is for.
Neither is a protocol problem, and unlike a lost session nothing durable is destroyed — but
"the protocol is stateless now" does not by itself buy you a graceful replica loss.

## The use case

The server is a campaign-analytics toolset for a B2B SaaS marketing team, over a seeded
dataset that every replica generates identically from the same seed (so any difference between
replicas is caused by the protocol, never by the data). Five tools:

| Tool | What it does |
|---|---|
| `list_campaigns` | List campaigns, filtered by status / channel / segment |
| `get_campaign_metrics` | Spend, clicks, conversions, CPA, ROAS for one campaign over a date range |
| `top_channels` | Rank acquisition channels by ROAS |
| `open_analysis` | Start a multi-campaign comparison — **mints cross-call state** |
| `analysis_summary` | Return the ranked comparison — **resolves that state** |

The last two exist deliberately. A tool surface where every call is independent would be an
unfair test: it would make statelessness look free. `open_analysis` → `analysis_summary` is
the realistic case where a server genuinely needs to carry something between calls, and it is
where the two protocol revisions diverge most sharply:

- The **session-based** build stores the analysis in the replica's memory, keyed by session.
  Only that replica can resolve it.
- The **stateless** build follows the spec's guidance and mints an explicit handle. I made the
  handle self-contained — the payload is encoded into it and authenticated with an HMAC — so
  any replica can validate and read a handle it never issued, with no shared datastore at all.

Five topologies were measured: session behind plain round-robin; session with sticky routing on
`Mcp-Session-Id`; session with sticky routing on a client affinity key; session with a shared
Redis store; and stateless behind plain round-robin.

### Confirmed under a real agent workload, not just synthetic load

The failure-rate, latency and replica-kill numbers above come from a synthetic load generator,
and are labelled as such throughout. That leaves an obvious objection: maybe a real agent —
which retries, varies its calls, and decides for itself what to do next — experiences something
different.

So I checked. **Gemini 3.6 Flash** was given the tool list fetched live from `tools/list` and
ran **8 independent analyst episodes against each topology**, choosing every tool call itself,
with all of them executed through the same plain round-robin nginx.

| | Session-based (2025-11-25) | Stateless (2026-07-28) |
|---|---|---|
| Live MCP requests | 85 | 49 |
| Observed failure rate | **68.24%** | **0.00%** |
| Synthetic prediction | 66.67% | 0.00% |
| Gap | **1.57 pp** | 0 |
| Requests issued per one that landed | 3.15 | 1.00 |
| Episodes that produced an answer | **2 of 8** | **8 of 8** |

**The live rate matches the prediction to within 1.6 percentage points.** The `(N-1)/N` result
is not an artifact of a synthetic driver — a real model, picking its own tool calls, hits
exactly the rate the replica count implies. nginx spread the live requests evenly in both cases
(28/29/28 and 16/17/16 across three replicas).

Two things only the live run showed me:

- **The agent-level cost is a multiplier, not just a failure rate.** Against the session-based
  deployment the model had to issue **3.15 MCP requests for every one that landed**, because it
  retried each rejection until one happened to reach the replica holding its session. That is
  3× the latency and 3× the token spend for the same work.
- **Retrying is not enough to save it.** Only **2 of 8** session-based episodes produced an
  answer at all, against **8 of 8** on the stateless deployment. Earlier, before I made the
  client retry tool discovery, session-based episodes could not even get started: `tools/list`
  is itself an MCP request, so the agent failed before it had a tool surface to reason about.

I originally intended to drive this with Gemini, hit `RESOURCE_EXHAUSTED` mid-build and moved
to Moonshot's Kimi, then moved back once the Gemini key was topped up. The driver supports
both (`--provider gemini|kimi`).

### Cost

The protocol results cost nothing to produce — they are synthetic load against local
containers. The only paid component is the live agent batch, which used **234,961 Gemini tokens
(204,128 in / 12,109 out) across 91 model requests** on `gemini-3.6-flash`; the exact usage is
recorded in `results/llm_batch.json`. Some earlier exploratory runs used Moonshot's Kimi models
on a balance shared with other work, so I am not attributing a dollar figure to those — the
token counts in the committed artifact are the auditable number.

## Results

Every number on the site is read from the committed JSON in [`results/`](results/):

| Artifact | What it holds |
|---|---|
| `failure_rate_sweep.json` | Measured vs predicted failure rate at 2–5 replicas, with replica distribution |
| `stateful_flow.json` | Six-call agent flow across all five topologies, with error taxonomy |
| `latency.json` | p50/p95/p99 and throughput at concurrency 1, 8 and 32 |
| `replica_kill.json` | Per-request traces from five kill trials per topology |
| `llm_batch.json` | 8 live Gemini agent episodes per topology: every MCP request attempt, plus full transcripts |
| `meta.json` | Host, load balancer and server configuration for the run |

Headline, at three replicas behind plain round-robin, 1,200 requests per configuration:

| | Session-based (2025-11-25) | Stateless (2026-07-28) |
|---|---|---|
| Request failure rate | **66.67%** (predicted 66.67%) | **0.00%** |
| Six-call agent flows completed | 0 of 30 | 30 of 30 |
| Extra infrastructure required | sticky routing or a shared store | none |
| Survives losing a replica mid-sequence | no — 100% of post-kill requests failed, in every trial | yes — 0 failed requests, in every trial |

And what the two workarounds actually buy, on the same six-call flow at three replicas:

| Topology | Flows completed | Extra infrastructure | Survives a replica loss |
|---|---|---|---|
| Session, plain round-robin | 0 of 30 | none | no |
| Session, sticky on `Mcp-Session-Id` | 8 of 30 (≈`1/N`) | LB hash policy | no |
| Session, sticky on a client affinity key | 30 of 30 | LB hash policy **+ a client-side contract** | no — 100% post-kill failure |
| Session, shared Redis store | 30 of 30 | **a Redis to run** | yes — 0% post-kill failure |
| Stateless, plain round-robin | 30 of 30 | none | yes — 0% post-kill failure |

## Docs

- [Architecture](ARCHITECTURE.md) — system design, components, data flow, deployment
- [PRD](PRD.md) — problem statement, scope, success criteria

## Running locally

```bash
# 1. Bring up 15 containers: 5 session replicas, 5 stateless replicas,
#    3 session+Redis replicas, Redis, and one nginx exposing every topology.
docker compose up -d --build

# 2. Set up the benchmark client (httpx is the only dependency).
python3 -m venv .venv && .venv/bin/pip install httpx

# 3. Run every experiment and write results/*.json.
.venv/bin/python -m bench.run_all

# 4. Optional: run the live agent batch (needs GEMINI_API_KEY, or
#    --provider kimi with MOONSHOT_API_KEY).
.venv/bin/python -m bench.llm_batch --provider gemini --episodes 8

# 4b. Check every artifact is present and internally consistent.
.venv/bin/python -m bench.verify_artifacts

# 5. View the site locally.
./publish-site-data.sh
python3 -m http.server -d site 8000   # then open http://localhost:8000

docker compose down
```

Individual endpoints, if you want to poke at them by hand:

| Port | Topology |
|---|---|
| `8102`–`8105` | Session-based, round-robin, 2–5 replicas |
| `8202`–`8205` | Stateless, round-robin, 2–5 replicas |
| `8206` | Stateless, round-robin, POST retry enabled |
| `8303` | Session-based + shared Redis store, round-robin |
| `8403` | Session-based, sticky on `Mcp-Session-Id` |
| `8404` | Session-based, sticky on `X-Client-Instance` |

```bash
# A complete 2026-07-28 tools/call — no handshake, no session
curl -s localhost:8203/mcp \
  -H 'MCP-Protocol-Version: 2026-07-28' \
  -H 'Mcp-Method: tools/call' -H 'Mcp-Name: top_channels' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{
        "name":"top_channels","arguments":{"limit":3},
        "_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28"}}}'
```

## Stack

- **Servers** — Python 3.11, bare ASGI app on uvicorn 0.35 (no web framework, so nothing
  sits in the request path that could contaminate the latency comparison). One codebase,
  three modes selected by `MODE`: `session`, `session_redis`, `stateless`.
- **Load balancer** — nginx 1.27-alpine, default round-robin, keepalive upstreams, plus
  consistent-hash variants for the sticky topologies.
- **Shared store** — Redis 7-alpine, used only by the session workaround topology.
- **Clients** — hand-written MCP clients for both protocol revisions (httpx), so every byte
  on the wire is deliberate and both revisions run through the same code path.
- **LLM** — Gemini 3.6 Flash via its OpenAI-compatible endpoint (Kimi via Moonshot also supported).
- **Site** — one static HTML file, hand-rolled SVG charts, no JavaScript dependencies; it
  fetches the committed JSON artifacts at load time.

## Deployed via

GitHub Pages, served from the `gh-pages` branch (built site at the branch root; `main` keeps
the source and the authoritative `results/*.json`). The GitHub Actions workflow I would
normally use is committed at [`deploy/github-pages-workflow.yml`](deploy/github-pages-workflow.yml)
but is inert — the credential I had lacked `workflow` scope, so a push touching
`.github/workflows/**` is rejected. See [`deploy/README.md`](deploy/README.md).

## Limitations

The load generator and all 15 containers share a single host, and each replica runs one
uvicorn worker, so absolute latency and throughput are far lower than a real network
deployment — only the comparison *between* topologies at the same concurrency is meaningful.
At concurrency 32 the load generator itself is the bottleneck. The failure-rate result does
not depend on any of that: it is determined by routing, and it is exact.

---
Part of an ongoing series of small, real-world builds trialing frontier AI models, frameworks,
and tools as they ship.
