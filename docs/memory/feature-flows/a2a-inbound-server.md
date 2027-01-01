# A2A Inbound Server (ent#157) + A2A Control over MCP (ent#160)

The serving half of A2A interop. The #737 Agent Card *describes* an agent; this
lets an external orchestrator (AWS Bedrock, Azure Copilot, Google ADK, any A2A
SDK) **task** it — discover a Trinity agent from a spec-shaped well-known URL,
then drive it over JSON-RPC 2.0 with no Trinity-specific client code.

Exposure is **opt-in per agent and default OFF** (`agent_ownership.a2a_exposed`).
Until an owner turns it on, nothing is publicly reachable and every public route
answers a uniform 404 — indistinguishable from an agent that doesn't exist.

Protocol target is **`0.3.0`** (the v0.3.x method set: `message/send`,
`message/stream`, `tasks/get`, `tasks/cancel`, lowerCamel casing). The card's
earlier `"1.0"` was a placeholder with no endpoint behind it; once the card
points at a real JSON-RPC server, the advertised version has to match what
answers.

## Layers

| Layer | File | Notes |
|-------|------|-------|
| Router (card) | `src/backend/routers/a2a.py` → `router` | `GET /api/agents/{name}/a2a/agent-card` — authenticated (`AuthorizedAgentByName`), any accessible agent (#737) |
| Router (inbound) | `src/backend/routers/a2a.py` → `a2a_server_router` | Prefix-less so external clients get spec-shaped paths: `GET /a2a/{name}/.well-known/agent-card.json` + `POST /a2a/{name}` (ent#157) |
| Card generator | `src/backend/services/a2a_card_service.py` | `generate_a2a_card` — pure; `template.yaml` → card, `capabilities[]`→`skills[]`, `use_cases[]` as examples. **Known limit (trinity-enterprise#584):** everywhere else `capabilities:` are template tags and a capability is described by its SKILL.md `description:` (requirements/skills.md §23); the card still lists the tags (id = name = tag, each with the agent's description). Moving it to skills, and remapping curated tag lists, is trinity-enterprise#178 |
| Allow-list seam | `src/backend/services/a2a_gate.py` | Open-core provider protocol; OSS registers none → allow. **Fails open** by design |
| DB | `src/backend/db/agent_settings/` + `db/schema.py` / `db/tables.py` | `a2a_exposed` getter/setter on the `AgentOperations` mixin (Invariant #2) |
| MCP tools | `src/mcp-server/src/tools/a2a.ts` (+ `a2a.test.ts`) | ent#160 control surface (Invariant #13) |
| UI | `components/A2aPanel.vue` | Settings › Channels: exposure toggle, card URL, advertised skills, inbound allow-list, outbound endpoints |
| Front door | `src/frontend/nginx.conf` + `nginx-server.conf` | `location /a2a/` → backend, `proxy_buffering off` for SSE; appends the caller to `X-Forwarded-For`, which the backend's client-address middleware reads from this trusted hop only (ent#873) |

## Endpoints

| Method | Path | Auth | Purpose |
|--------|------|------|---------|
| GET | `/api/agents/{name}/a2a/agent-card` | `AuthorizedAgentByName` | The #737 card. Unaffected by `a2a_exposed` |
| GET | `/a2a/{name}/.well-known/agent-card.json` | **None** | Public discovery for an exposed agent. Per-IP rate limited. Uniform 404 otherwise |
| POST | `/a2a/{name}` | Bearer MCP API key | JSON-RPC 2.0 task endpoint. Fail-closed 401 before any envelope parse |

JSON-RPC methods: `message/send`, `message/stream` (SSE), `tasks/get`,
`tasks/cancel`. `tasks/resubscribe` returns an explicit unsupported error
(`-32004`) rather than a method-not-found, so a client can tell "phased" from
"typo".

Protocol errors ride the JSON-RPC envelope at **HTTP 200** (that's the spec's
shape). Auth is the deliberate exception — a 401 happens at the dependency,
before an envelope exists to carry an error.

## The three gates on an inbound task

`_authorize_inbound` runs all three before any work, in this order:

1. **Exposed?** `db.get_a2a_exposed(name)` — else 404.
2. **Accessible?** `db.can_user_access_agent(...)` — else 404, *byte-identical*
   to the previous branch. Exposure is not access: an exposed agent the caller
   can't reach must be indistinguishable from one that doesn't exist, or the
   difference is an enumeration oracle (Invariant #8).
3. **On the allow-list?** `a2a_gate.check_inbound_allowed(...)` — else 403.
   This one is a *restriction on an already-authenticated caller*, not a
   security boundary: it runs last, and it fails open.

## Who may poll or cancel a task (#3751)

Each door binds a task handle to the caller that minted it:

| Door | Binding |
|---|---|
| Bearer (MCP key or JWT) | `routers/a2a.py::_bearer_started_by` — the row's `triggered_by == "a2a"`, `source_user_id == caller.id` (never None), `source_mcp_key_id == caller.mcp_key_id` (None on both sides for a JWT). An agent's key is matched by the key alone: its row records the person of the turn it acts in, or nobody |
| AAuth | `aauth_inbound.execution_owned_by(exec_id, identity)` |
| Paid | `_payer_for_task` — the payer bound to the row |

The key id, not the user id, is the bearer identity: every agent key of one
owner resolves to that owner's user id and role, so the user id alone would let a
sibling agent poll another agent's task. There is no owner/admin override for the
same reason. A refusal is the unknown-id `Task not found` (no existence oracle),
and a refused `tasks/cancel` signals nothing. A re-minted key loses its in-flight
tasks, as it loses its `messageId` namespace. This scopes the A2A task handle
only; `GET /api/agents/{name}/executions/{id}` and its terminate route are the
execution REST surface (trinity-enterprise#875). Pinned by
`tests/unit/test_3751_a2a_bearer_task_scope.py`.

## `messageId` dedup — why the scope carries the caller

Invariant #18 wants a re-delivered task to not double-execute, and A2A's
`messageId` is the obvious key. It is also **peer-controlled**: SDKs generate it
automatically and the spec only requires uniqueness *per client*. `"req-1"` is
the spec's own worked example.

So the scope is `a2a:{agent}:{principal}` (`_a2a_idem_scope`), never
`a2a:{agent}` alone. With an agent-only scope, two callers sharing an agent
collide on `"req-1"` and the second caller receives the **first caller's stored
snapshot** — which carries the agent's full response text — while their own task
silently never runs.

The principal prefers `mcp_key_id` over `username` because agent-scoped keys all
resolve to the same owner user; the key id is what distinguishes two agents
calling on one owner's behalf. Same caller + same `messageId` still dedups
normally — a collision can only ever replay the caller's *own* prior result.

This differs from the `make_agent_scope` house shape (`chat.py`, `fan_out.py`)
on purpose: there, `Idempotency-Key` is opt-in and deliberately chosen by the
caller; here the key is automatic and collision-prone.

## Rate limiting the public route

The well-known route is unauthenticated and its URL is **published by design**,
so the agent name is public. Each hit costs a DB read → a live uncached Docker
API call → an HTTP call into the agent container (5s timeout) — all inside an
`async def`, so an unthrottled flood stalls the event loop and hammers the fleet
from one URL.

`A2A_CARD_RATE_LIMIT = 60` per `A2A_CARD_RATE_WINDOW = 60`s per IP, via the
shared `services/rate_limiter` (Redis sliding window, fail-open), enforced
**before** any of that work — limiting after the expensive part would not fix
the flood. The key is the canonical client address `routers.public._get_client_ip`
returns — since trinity-enterprise#873 a plain reader of what
`utils/client_ip.ClientAddressMiddleware` resolved for every request, so
headers from anything but a trusted proxy (`architecture/security.md` §1a)
cannot choose it. The address is attribution and rate-limit identity only; it
never authenticates an inbound caller (every inbound call needs a credential or
payment, whatever its source). Mirrors `public.py` (`PUBLIC_LINK_LOOKUP_RATE_LIMIT`), `files.py`
(`_DOWNLOAD_RATE_LIMIT`), and `webhooks.py` (#1424).

The JSON-RPC body is capped at `_MAX_RPC_BODY_BYTES` (1 MB) **before** parsing —
nginx caps at 25m, but `:8000` may be reachable directly.

## Cancellation is honest

`tasks/cancel` reports what actually happened, because the alternative is a
caller who believes a task is dead while it drains, runs, bills, and performs
side effects:

| Row state | Action | Result |
|-----------|--------|--------|
| terminal (`success`/`failed`/`cancelled`) | none | `-32002` TaskNotCancelable |
| `queued` | `db.cancel_queued_execution` (backlog CAS) | `canceled`, agent registry never consulted |
| running | `terminate_execution_on_agent` | `canceled` on True; `-32002` on False |

A queued row has no container process to signal — a registry call 404s, and the
old code discarded that `bool` and reported success anyway. The CAS is what
makes a lost race honest (cf. #1082 status-as-projection).

`_a2a_state_for` maps `cancelled` → `canceled`, not `failed` — A2A treats them
as distinct terminal states.

## SSE (`message/stream`)

Emits a `working` status event, runs the turn, then a terminal task event.
Non-incremental (the agent turn is atomic) but spec-shaped, so a streaming
client attaches and receives the result.

A client disconnect raises `asyncio.CancelledError` — a `BaseException` since
3.8, so a plain `except Exception` never sees it. The generator catches it
explicitly, calls `idempotency_service.fail(decision)`, and re-raises; without
that the row stays `in_flight` and every retry with that `messageId` gets
"already in progress" for the full 24h TTL.

Replay of a completed `messageId` returns **SSE** for `message/stream`
(`_replay_stream`) and JSON for `message/send` — a streaming SDK has an
event-stream parser attached and breaks on a bare JSON body.

## Execution bridge

`_run_a2a_task` → `task_execution_service.execute_task(triggered_by="a2a")` —
the standard stack, so A2A tasks get slots, capacity admission, the dispatch
breaker, activity rows, and cost tracking like any other trigger.

**All three trigger constants are wired** (the class in `learnings.md`
2026-07-30 — the one that degrades to "no filter" fails silently and lies):

| Constant | File | Value | Why |
|---|---|---|---|
| `_TRIGGER_BUCKETS` | `db/schedules/analytics.py` | `"Agent-to-agent"` | an inbound A2A task IS agent-to-agent work; it shares the bucket with `agent`/`self_task` rather than landing in `Other` |
| `_VALID_TRIGGERS` | `routers/executions.py` | listed | an unlisted value degrades to **no filter**, so `?triggered_by=a2a` would return every execution on the install |
| `_AUTONOMOUS_TRIGGERS` | `services/task_execution_service.py` | listed | **the judgement call.** The set means "no human is watching the reply", so an unresolved slash-command run earns an Operating Room alert (#1410). A2A is dispatched by a remote *machine* caller — structurally the same as `agent`, which is already in the set — so nobody on this install sees the "Unknown command" text come back. The interactive-ish triggers deliberately left out (`manual`, `mcp`, `public`, `chat`, `session`) all have a person reading the reply. |

## Long turns: `working` + poll (#3749)

`message/send` used to hold the HTTP request for the whole agent turn. The
bundled client's 30 s read timeout (`A2A_RPC_TIMEOUT`, `services/a2a_client.py`)
then turned any longer turn into a 504, and the caller never learned the
execution id. The request is now bounded and the turn is not:

1. **Mint.** `_mint_a2a_execution` creates the execution row *before* dispatch.
   The row is created `running`, with `model_used` resolved (`execute_task`
   stamps it only on rows it creates itself) and `subscription_id`
   best-effort. `execute_task(execution_id=...)` then skips its own row
   creation. This is the pre-created-row contract `/chat` uses. The
   idempotency claim is attached to the id at once (`attach_execution`). If
   the mint fails, the claim is released with `fail()` and the caller gets
   `-32603`. There is no fallback to an un-minted dispatch.
2. **Detach + hold.** `_finish_send` holds the pre-#3749 tail unchanged:
   terminal Task, `complete()` with the snapshot, AAuth ownership and activity,
   the single `a2a_task` audit row. It runs as an `asyncio` task, kept alive by
   a strong reference in `_INFLIGHT_SENDS` (#1968). `_hold_turn` waits with
   `asyncio.wait`, never `wait_for`, under `A2A_SEND_WORKING_AFTER_SECONDS =
   25.0`. That value is strictly under the client's 30 s and leaves room for a
   10 s cold card fetch inside the MCP tool's 40 s outer limit.
   `test_budget_is_below_client_rpc_timeout` pins both inequalities. Inside the
   budget, the response and the snapshot are byte-identical to before.
3. **Early answer.** Past the budget, the router answers from the **row**
   (`_task_from_row`): `queued` → `submitted`, `running`/`pending_retry` →
   `working`, a terminal row → the terminal Task (the turn ended at the
   deadline), and `skipped` → `rejected`. It writes no snapshot and no audit
   row. The claim is completed exactly once, by the tail, at the terminal.
   AAuth: `remember_execution` (now `bool`) is written **before** the id is
   disclosed. If it returns `False`, the request keeps holding, because the
   id would 404 on that caller's `tasks/get`.
4. **`configuration.blocking`** (A2A v0.3 `MessageSendConfiguration`). `true`
   holds the whole turn (the old behaviour). `false` answers right after the
   mint. Absent or non-bool uses the budget. `message/stream` ignores it.
5. **Replay.** A re-send of a running `messageId` (`in_flight` with an attached
   `execution_id`, scoped to the caller principal and checked against
   `agent_name`) is answered from the row, so it gets `working` while the turn
   runs and the terminal Task once the row has finished. That holds even
   before the tail completes the claim, and after a restart mid-turn. A claim
   with no id keeps the retryable `-32603`.

**Paid door.** The mint happens inside `execute()`, after verify, dedup and
the allow-list, so an unverified stranger never leaves a `running` row behind.
The id travels back through `_TurnHandle.minted`. At the deadline with no id
yet, the request waits for the mint or the terminal, whichever comes first.
Before it answers `working`, it writes a `verify` row carrying the id for the
admitted payer (captured by `run_a2a_paid_turn(on_verified=...)`), so
`payer_owns_execution` is true mid-turn. That is the third `verify` row for
the turn and is accepted (T6). A paid re-send while the turn runs keeps the
shared orchestrator's `IN_FLIGHT` refusal (T2). The payer may `tasks/cancel`
mid-turn: the turn is never settled and delivers no answer (T5).

**The caller went away.** The app's HTTP middleware does not cancel a handler
on client disconnect ([execution.md](../architecture/execution.md), Interactive
turns on a pilot). Whether or not the handler is ever cancelled, the detached
turn is not: it runs to its terminal, completes the claim and writes its audit
row. The waiter inside `dispatch_and_await_terminal` is the detached turn, so
its "caller went away" branch (a queued row left CANCELLED) can only fire at
loop shutdown. A queued A2A turn whose caller left is claimed and run, bounded
by `claim_budget`, and its result waits on `tasks/get`. A loop-shutdown
`CancelledError` inside the tail re-raises **without** `fail()`. The container
may still be running the turn, and the row is what a replay answers from.

Residual, stated: a backend restart mid-turn loses that turn's `a2a_task`
audit row, as it did before, while the row, `tasks/get` and replay still
answer. Tests: `tests/unit/test_3749_a2a_working_task.py` (drives
`_dispatch_jsonrpc` / `_send_paid_task` under `asyncio.run` with an
Event-gated dispatch stub, because `TestClient` request loops would kill a
detached task).

## Schema / migration

`agent_ownership.a2a_exposed INTEGER DEFAULT 0` — dual-track (Invariant #3):

| Track | Artifact |
|-------|----------|
| SQLite | `db/migrations.py` → `_migrate_agent_ownership_a2a_exposed` |
| PostgreSQL | `migrations/versions/0035_agent_ownership_a2a_exposed.py` (`down_revision = "0033_agent_evaluations"` — re-chained onto the dev head at the 2026-08-05 rebase; the branch must carry exactly ONE Alembic head or `alembic upgrade head` refuses the branched graph, which is a PostgreSQL boot failure. 0034 is skipped deliberately: PR #1901 holds `0034_skill_sources` unmerged off the same head, so whichever lands second re-chains — skipping the number keeps the filenames from colliding too) |
| Fresh DDL | `db/schema.py` + `db/tables.py` |

## Open-core split

The public repo owns the whole serving mechanism: both routes, the exposure
column, the execution bridge, and the `a2a_gate` seam. A private module can
register an allow-list provider and the entitled exposure setter; OSS registers
neither, so in an OSS-only build every agent is non-exposed and the public routes
are inert — safe by default.

`services/a2a_gate.py` is a **seam file**: its comments describe the mechanism
only and must never name a private table or the paid catalog (the #1461 class).
It is listed in `SEAM_FILES` in `.github/workflows/enterprise-docs-guard.yml`,
which greps it on every build.

Merge ordering: this OSS surface lands **before** the companion enterprise module
that imports `a2a_gate` and `get_a2a_exposed` / `set_a2a_exposed` — none of which
exist in OSS until it does.

## Testing

`tests/unit/test_157_a2a_inbound_server.py` (44 tests). The harness patches the
names the router hoisted into its **own** module globals — the unit harness loads
a duplicate `services.*` module, so patching `services.task_execution_service`
directly does not reach the router.

Covered: uniform 404 (non-exposed, nonexistent, exposed-but-inaccessible, and
byte-identical bodies across branches); JSON-RPC envelope errors; the fail-closed
401; per-caller dedup scoping incl. an end-to-end proof that caller B's task
executes rather than replaying A's snapshot; the rate limit and its ordering
ahead of Docker/DB work; honest cancel across queued/terminal/failed-terminate;
state mapping; SSE working→final; allow-list allow/deny/fail-open.

Verified live against a running stack (backend bind-mounts `src/backend`, so the
checked-out branch is what serves): flooding the public card gave 57×200 then
18×429 with `Retry-After: 50`; unauthenticated JSON-RPC gave 401; a 1.1 MB body
gave `-32600 "Request body too large"`; a non-exposed agent and a nonexistent one
both gave 404; an exposed agent served a `0.3.0` card.

## Related Flows

- [mcp-agent-exposure.md](mcp-agent-exposure.md) — the sibling per-agent exposure
  flag (#846); same "publish a surface, never bypass the access gate" shape
- [mcp-connector.md](mcp-connector.md) — the other "external client reaches one
  agent" surface, via a scoped key rather than a public route
- [task-execution-service.md](task-execution-service.md) — what `execute_task`
  does with an A2A-triggered turn
- [idempotency-keys.md](idempotency-keys.md) — the trigger-boundary dedup layer
  `messageId` plugs into (Invariant #18)

## Exposed-skills filter (ent#180)

The card's `skills[]` is derived from the agent's `template.yaml capabilities[]`
(§32.1). `services/a2a_gate.py` carries a second provider hook —
`exposed_skills(agent_name) -> Optional[List[str]]` — and
`routers/a2a.py::_card_with_exposed_skills` applies it to **both** card surfaces
(public well-known + authenticated per-agent), so they can never disagree and a
future third surface inherits the filter.

OSS registers no provider, so the filter is the identity function and cards are
unchanged. `None` from a provider means "no opinion" → advertise everything (the
unconfigured default); `[]` means advertise nothing. A provider error or a
malformed return advertises unfiltered and logs at WARNING — fail-open, matching
the seam's other hook.

**Disclosure only.** `message/send` dispatches free-form text via `execute_task`,
so an unadvertised skill is hidden, not unreachable. Anything that constrains
what an external caller can actually reach would be a different mechanism
(`allowed_tools`/guardrails) with its own threat model.

## Payment gate (ent#679)

The door authenticated a Trinity MCP key and nothing else, so a stranger —
including a remote Trinity holding a perfectly good x402 payment token — got
**401** and could never reach a 402, never pay, never be served. Requirement:
`requirements/mcp.md` §32.6.

**One branch, decided by the principal.** `Depends(get_current_user)` became
`Depends(get_user_or_anonymous)`, a sibling that returns `None` on a **401 only**
and re-raises a **403**. That asymmetry is the point: the connector and
ephemeral-key fences raise 403, and a credential Trinity recognised and then
fenced must not slide onto the payment path and buy the access it was refused.

```
principal is not None  → TODAY'S PATH, byte-identical: the three gates → dispatch.
                         No facilitator call, no payment row, no payment metadata.
principal is None      → per-IP + per-agent rate limit (before any DB/SDK work)
                         → not exposed, or not priced   → today's 401 bytes + WWW-Authenticate
                         → priced but SDK absent        → 501
                         → exposed AND priced           → payment path
```

The free path is unchanged for internal fleet traffic, owner/shared callers and
subscription tenants — by construction, not by a carve-out. The only agents
whose anonymous answer differs from before are **exposed AND priced**, which
their public well-known card already publishes.

**Token, metadata first.** `params.message.metadata["x402.payment.payload"]` is
re-encoded to the access token the facilitator consumes; the `payment-signature`
header is the deprecated fallback. Metadata wins when both are present (the
provider SDK's own precedence), so a client migrating between rails cannot have
a stale header decide what it pays with. Re-encoding is signature-safe: the
EIP-712 signature lives *inside* the payload, not over the base64 envelope.
Every malformed shape falls through to the 402 rather than raising — all of it
is caller-controlled input on a route reachable with no credential.

**No extension handshake.** Trinity speaks the x402 message vocabulary and does
not negotiate. Nothing reads or emits `X-A2A-Extensions`.

**402/403 come from the paid door's own builders.** One requirements builder, two
doors — a 402 built differently from the later verify is a rejection the caller
cannot act on. `resource.url` names **this** door (`/a2a/{name}`): an x402 token
signs the resource URL, so a token minted against `/api/paid/{name}/chat` cannot
authorize an A2A call.

**The money logic is not here.** `services/paid_turn_service.py` is shared with
`routers/paid.py`, so the #1018 settle/replay/`success_unsettled` branches exist
once. `services/a2a_payment_gate.py` is only the A2A-shaped adapter: what a token
looks like on this wire, what a refusal looks like, and how an outcome becomes a
Task. Settlement detail: [nevermined-payments.md](nevermined-payments.md).

**The allow-list seam flips direction here.** `a2a_gate`'s allow-list fails
**open** for an authenticated caller (a restriction layered on auth). For a payer
it is consulted after verify with identity `x402:{payer}` and fails **closed** —
on this path the payment *is* the authorization, so a seam failure must not
void a configured control.

**A payer can retrieve what it paid for.** `tasks/get` / `tasks/cancel` are
allowed when the token verifies **and** the wallet matches that execution's
payment-log rows. Every mismatch — including payer A polling payer B's existing
task — answers byte-identical `-32001`, so the binding is not an existence
oracle. The binding is written **when the turn's result exists, before the
settle**: `run_paid_turn` logs a `verify` row carrying the execution id as soon
as `execute()` returns, because when only the `settle` / `settle_failed` rows
carried the pair, a payer was locked out of a finished task while its settle was
still running, and for good when a concurrent settle wrote no row. Since #3749
it is **also** written mid-turn when the turn outlives the `message/send`
budget: the router writes the same `verify` row for the admitted payer before
it answers `working` (see [Long turns](#long-turns-working--poll-3749)). A
poll during the turn then reads `working`, and a payer's `tasks/cancel`
cancels the turn, with no settle and no answer. No schema change; those
columns were already on the row.

**A refusal is classified once, rendered twice.** `routers/a2a.py`'s
`_classify_paid_refusal` is the single table, consumed by `message/send` (which
can answer with an HTTP status) and by `message/stream` (which cannot — the
status line is gone by the time the body generator runs). Two properties it
exists to hold: a verify that could not DECIDE — facilitator timeout, SDK error,
saturated concurrency gate — is **our** unavailability, so it answers a JSON-RPC
error with `data.retryable: true` rather than the 403 a remote Trinity reads as
"stop retrying and buy another token", and is logged as a `verify` attempt
rather than a `reject`; and the stream never answers `-32001` for a payment
condition, since that is A2A **TaskNotFound** and tells a client its task
vanished when the truth is "pay" / "not allowed" / "retry". `data.code`
(`payment_rejected` · `verify_unavailable` · `not_allowed` · `in_flight` ·
`execution_error`) is the discriminator those four instructions need. The paid
door keeps its own 403 bytes unchanged.

**Attribution, no schema change.** The payer wallet on the `settle` row, the
execution row (`triggered_by="a2a"` + principal fields) and the platform audit
row (IP + payer) already carry it. No column, no migration.

**`triggered_by="a2a"` joins `INTERACTIVE_TRIGGERS`.** A remote caller waits
in-line on both the free and the paid path, so both get the caller-went-away
cancel and the claim budget — this changes queue treatment for the **principal**
path too, deliberately, and keeps the `a2a` analytics bucket honest rather than
filing paid A2A calls as REST paid chats.

### The card states the price

`_card_with_exposed_skills` is still **the** single card producer (ent#180
FR-3), and it gains one step: `a2a_card_service.with_payment_extension`. A priced
agent's card declares a `urn:nevermined:payment` extension carrying `agentId`,
`planId`, `credits`, `paymentType` and `paymentInfoUrl`
(`GET /api/paid/{name}/info`, the public "where to buy" document), so an
x402-speaking client mints a token from the card alone and meets the paywall on
its **first** request.

- The card builder stays pure; the config read lives in the router, like the
  skills provider lookup, and uses the no-decrypt `get_nevermined_config` — the
  card publishes plan ids, never the API key.
- **An unpriced or disabled agent's card is returned by identity** — byte-identical
  to before. Every install that sells nothing is untouched.
- The **official** A2A x402 extension URI is deliberately **not** declared, even
  though the provider SDK's own card helper appends it. Declaring an extension
  advertises its activation handshake; a generic client would activate it and
  then wait for a negotiation that never comes.
- `credits: 0` is a Nevermined **duration** plan (charged by time), declared as
  `paymentType: "dynamic"` — `fixed`/0 reads as free and the SDK's own card
  validator rejects that shape for a paid plan.
- Fail-open: an unreadable payment config serves the card with no price block
  and logs at WARNING. A card route has never 5xx'd, and the gate re-reads the
  config and still answers 402, so the only cost is a priced agent briefly
  looking free.

**In an OSS-only build, a configured price block points at a door that 404s.**
Exposure is set only by the entitled provider, so the paid A2A door is not
reachable; the card says what the agent *costs*, not that the door is *open*.
That is the same open-core line the paid chat door has always had — the gate is
OSS mechanism with no new entitlement and no enterprise-submodule code.

### Payment-gate testing

`tests/unit/test_ent679_a2a_payment_gate.py` (the gate, over a TestClient),
`tests/unit/test_ent679_paid_turn_service.py` (the shared orchestrator at its own
layer, with the paid door's three existing test files unedited as the behaviour
net) and `tests/unit/test_ent679_a2a_priced_card.py` (the card, both surfaces).

The real facilitator (verify + settle) and what a duration-plan settle actually
burns are **not** provable from the SDK source and are a live sandbox run before
merge, not a unit test. Stated rather than hidden.

## Outbound endpoint allowlist (trinity-enterprise#838, outbound-only since trinity-enterprise#885)

Requirements: `requirements/mcp.md` §32.7.

The admin's "trusted networks" list (setting key `a2a_trusted_networks`, name
kept) is read **only on the outbound side**. Nothing on this inbound server
consults it: every inbound call needs a Trinity credential or an x402 payment,
whatever network it arrives from.

```
caller instance (agent → call_a2a_agent)                 provider instance
  a2a_outbound_service.register / call_agent               POST /a2a/{name}
   └ validate_endpoint → validate_a2a_endpoint_url          │ no credential → _anonymous_jsonrpc
       public-HTTPS rule refuses (http / CGNAT)             │   limiter first; free path → 401
       └ _validate_trusted_a2a_url(entries)                 │   (x402 path unchanged, ent#679)
           name entry or CIDR; never metadata/              │ Trinity key → _authorize_inbound
           loopback/platform; addresses pinned              │   (exposure, allow-list, access)
   http://inst.<tailnet>/a2a/{name}  + Bearer key ──────►   │     → dispatch(triggered_by="a2a")
```

- **Storage**: `system_settings['a2a_trusted_networks']` (JSON list, typed
  admin route only, the generic `PUT /api/settings/{key}` refuses the key).
- **Checked twice**: when an endpoint is registered and again on every call
  (`a2a_client` re-validates and pins the resolved addresses), so a name that
  later resolves outside the allowed set is refused at call time.
- **Off the list**: the v0.9.5 refusal, unchanged — `endpoint_private_address`
  for a private/CGNAT address, `endpoint_not_https` for `http://`.
- **Removed before 1.0 (ent#885)**: the keyless door, the internal-only scope
  (`_internal_gate`, the card's internal base URL, the `a2a_internal_base_url`
  setting), the inbound source resolution (proxy-container `X-Real-IP` trust,
  cloudflared header sniffing) and the `source_host` attribution. The columns
  `agent_ownership.a2a_scope`, `a2a_keyless_internal` and
  `schedule_executions.source_host` (SQLite migration `a2a_internal_scope`,
  Alembic `0096_a2a_internal_scope`) stay in the DDL, unread and unwritten; an
  rc-era `internal` row is now an ordinary exposed agent. The exposure setter
  is `PUT /api/enterprise/a2a/{agent}/exposure {enabled}` again.
- **Tests**: `tests/unit/test_ent838_a2a_trusted_networks.py`,
  `tests/unit/test_ent885_outbound_allowlist.py`,
  `tests/unit/test_ent885_keyless_refused.py`,
  `src/frontend/tests/unit/a2aPanelNoScope.spec.js`.
