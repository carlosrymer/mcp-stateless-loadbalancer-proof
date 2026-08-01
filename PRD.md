# PRD — mcp-stateless-loadbalancer-proof

## Problem statement

The MCP `2026-07-28` revision removes protocol-level sessions and the `initialize` handshake.
The stated consequence is that any request can now land on any server instance behind a plain
round-robin load balancer, and that the sticky routing and shared session stores horizontal
deployments previously needed are no longer required at the protocol layer.

That is a claim about infrastructure, and it is the kind of claim that gets repeated in
architecture decisions without anyone checking it. Two things about it are worth testing
rather than assuming:

1. **Is the claim true, and how bad was it before?** "Sticky sessions were needed" is
   qualitative. If a session-based MCP server is put behind a round-robin balancer, what is
   the actual failure rate, and is it predictable from the deployment shape?
2. **What did the workarounds really cost?** Teams running remote MCP servers today have
   already paid for sticky routing or a shared session store. Knowing what that bought them —
   and what it did not — is what makes the migration decision concrete.

## Target user

Engineers who run, or are about to run, a **remote MCP server in production behind a load
balancer**: platform and infrastructure engineers sizing the migration to `2026-07-28`, and
engineers weighing whether the revision's breaking changes are worth adopting early. Secondary
audience: anyone evaluating whether the protocol change is real or marketing.

## Goals

- Test the specific claim — stateless MCP runs behind plain round-robin with zero affinity —
  with a measurement, not an assertion.
- Derive the expected failure rate for the session-based case from first principles *before*
  running it, and check the measurement against the prediction.
- Quantify what each workaround (sticky routing, shared session store) costs in added
  components, added latency, and added client-side contract.
- Show behaviour under a replica loss, which is where affinity fails hardest.
- Prove the tool surface works end to end under a real LLM, not only a synthetic driver.
- Be accurate about the specification, and correct the framing publicly wherever my starting
  description disagreed with the spec text.

## Non-goals

- Not a production MCP server, and not a reusable framework or SDK.
- Not a general MCP performance benchmark. Absolute latency on a single host is not a claim I
  can make; only relative comparisons at matched concurrency are.
- Not an evaluation of the LLM. The model is a driver, not the subject.
- Not a survey of everything in the revision. Authorization, MRTR, `subscriptions/listen` and
  the caching fields are implemented or described only as far as the load-balancing question
  requires.
- Not a migration guide.

## Scope (MVP)

One tool surface — five campaign-analytics tools over a seeded dataset, including a chained
`open_analysis` → `analysis_summary` pair that genuinely needs cross-call state — implemented
against both protocol revisions and deployed in five topologies:

| Topology | Protocol | Routing | Extra infrastructure |
|---|---|---|---|
| A | 2025-11-25 | plain round-robin | none |
| A1 | 2025-11-25 | consistent hash on `Mcp-Session-Id` | none |
| A2 | 2025-11-25 | consistent hash on `X-Client-Instance` | client-side affinity key |
| A3 | 2025-11-25 | plain round-robin | Redis shared session store |
| B | 2026-07-28 | plain round-robin | none |

Four synthetic experiments plus one real-LLM run:

1. **Failure-rate sweep** — independent requests at 2, 3, 4 and 5 replicas, measured against
   the `(N-1)/N` prediction.
2. **Stateful agent flow** — a six-call flow, two calls chained through state, across all five
   topologies.
3. **Latency and throughput** — p50/p95/p99 and successful throughput at concurrency 1, 8, 32.
4. **Replica kill** — a replica stopped mid-sequence, repeated over five trials per topology.
5. **Live agent batch** — 8 independent episodes per topology in which a real model chooses
   its own tool calls through the balancer, so the failure rate a real client experiences can
   be compared against the synthetic `(N-1)/N` prediction.

Plus a static site that presents the committed artifacts interactively.

## User stories

- As a **platform engineer**, I want to know the actual failure rate of a session-based MCP
  server behind round-robin, so that I can tell whether the sticky-routing requirement in my
  own deployment is load-bearing or cargo-culted.
- As a **platform engineer**, I want to see whether removing sessions costs latency, so that I
  can answer "what does this give up" in a design review.
- As an **infrastructure engineer**, I want to know what happens when a replica dies
  mid-conversation under each topology, so that I can size the blast radius of a rolling
  deploy.
- As an **engineer adopting the revision**, I want a worked example of replacing session state
  with an explicit handle, so that I can see what "mint a handle from a tool" means in code.
- As a **skeptical reader**, I want to open the raw JSON behind every chart, so that I can
  check the claims myself rather than trusting a graph.

## Success criteria

**Did the technology deliver on the claim being trialed? Yes — and more precisely than I
expected.**

- The stateless (2026-07-28) server ran behind a plain round-robin balancer with **zero
  failures** at every replica count from 2 to 5, across 1,200 requests per configuration, with
  no sticky routing, no shared store, and no client-side affinity contract. The claim holds
  exactly as stated.
- The session-based server failed at **exactly `(N-1)/N`** — 50.00%, 66.67%, 75.00% and 80.00%
  at 2, 3, 4 and 5 replicas, matching the prediction to four decimal places. nginx distributed
  requests perfectly evenly, which the `X-Replica-Id` counts confirm independently.
- The six-call agent flow completed **0 of 30 times** on the session-based round-robin
  deployment and **30 of 30** on the stateless one.

**Where it fell short, or needed a human assist:**

- The revision solves the routing problem, but it does not make a deployment
  failure-proof by itself. Because every MCP message is a POST, nginx will not retry it
  against another upstream by default, so killing a replica still produced occasional
  client-visible connection errors on the stateless deployment. One config line
  (`proxy_next_upstream error timeout non_idempotent`) took that to zero across all trials.
  Worth knowing before anyone concludes "stateless means nothing can go wrong".
- The specification does not warn you that the obvious sticky-session configuration is broken.
  Hashing on `Mcp-Session-Id` cannot work, because the `initialize` request has no session id
  yet. Finding this required inspecting which replica served each request; making affinity work
  at all required a client-side change. This is a good argument *for* the revision, but it is
  the kind of thing you only learn by running it.
- **Sessions barely cost latency.** Sticky routing was, if anything, marginally the fastest
  topology; the shared Redis store cost a consistent ~0.5 ms per request at concurrency 1 for
  its session-existence round trip. Anyone expecting this migration to make their server
  faster will be disappointed; the win is operational, not performance.
- A retrying agent partially masks a broken deployment, which is a warning about using
  end-to-end task success as a health signal. Against the session-based deployment the model
  had to issue 3.15 MCP requests for every one that landed, and still only 2 of 8 episodes
  produced an answer (versus 8 of 8 stateless).
- My own starting framing of the extensions system as `ext-*` was wrong and is corrected in
  the write-up: `ext-` is the repository convention, while protocol extension identifiers are
  reverse-DNS such as `io.modelcontextprotocol/tasks`.

## Risks / open questions

- **Single-host measurement.** Latency and throughput are bounded by one machine and one worker
  per replica; the load generator saturates at concurrency 32. Mitigated by labelling the
  caveat in the artifact itself and by resting the headline result on routing, which is
  host-independent.
- **In-process sessions may look like a strawman.** They are not — that is what the older
  revision permits and what most implementations did — but the shared-store topology is
  measured precisely so the comparison is not against the weakest possible version of A.
- **Round-robin is the easy case.** Least-connections or latency-aware balancing would
  redistribute the failures differently. The `(N-1)/N` derivation is specific to strict
  round-robin, and the artifacts say so.
- **Open question: how do gateways use `Mcp-Method` / `Mcp-Name` in practice?** The revision
  makes them REQUIRED so intermediaries can route and authorize on headers. I validate them,
  but I do not route on them. A follow-up could put per-tool authorization or rate limiting in
  nginx using those headers alone.
- **Open question: what does the Tasks extension do to this picture?** A durable task handle
  is conceptually the same move as the state handle I implemented, but task *execution* has to
  live somewhere. Whether that reintroduces an affinity requirement in practice is worth its
  own experiment.

## Timeline

Single sitting. Spec reading from primary sources first, then the server implementation
against both revisions, the compose topology and nginx configuration, the benchmark harness,
two full measurement passes (the second after correcting the dataset economics so the tool
surface returns believable B2B SaaS numbers), the real-LLM run, then the site and write-up.
