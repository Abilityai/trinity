# Feature Flow: Nevermined x402 Payment Integration (NVM-001)

> **Status**: Implemented (2026-03-04)
> **Spec**: `docs/requirements/NEVERMINED_PAYMENT_INTEGRATION.md`

## Overview

Per-agent monetization via Nevermined's x402 payment protocol. External callers pay per-request through a `payment-signature` HTTP header. Internal fleet traffic (MCP `chat_with_agent`) bypasses payment entirely.

## Flow: Paid Chat Request

```
External Caller
    |
    POST /api/paid/{agent_name}/chat
    + Header: payment-signature: <access_token>
    |
    ├─ No config/not enabled → 404
    ├─ No payment-signature → 402 Payment Required
    │     (includes plan_id, pricing, endpoint)
    ├─ Invalid token → verify_payment() fails → 403
    │     (log: action=reject)
    └─ Valid token
         ├─ verify_payment() → log: action=verify   (NO credit burn — settle burns)
         ├─ Idempotency gate (Invariant #18, #1018) — AFTER verify so a 403 never
         │    consumes a key. key = sha256(payment-signature ∥ message); a client
         │    `Idempotency-Key` header is accepted but ignored for derivation.
         │    ├─ in-flight duplicate → 409
         │    ├─ completed + settled snapshot → replay verbatim (X-Idempotent-Replay)
         │    └─ completed + UNSETTLED snapshot → re-drive settle_payment_once
         │         (idempotent via payment:{agent_request_id}); success → _finalize_settled
         │         (log settle + upgrade_snapshot → settled); a THIRD request replays settled
         ├─ TaskExecutionService.execute_task(triggered_by="paid")
         ├─ Execution raised → fail(idem) → 500 (no charge, retryable)
         ├─ Execution failed → fail(idem) → 200, NO response body (#1018), no settle
         ├─ Execution cancelled → fail(idem) → 200, response kept (#679), no settle
         └─ Execution success
              ├─ attach_execution(idem)
              ├─ settle_payment_once (effect-guarded, 3 retries, exp. backoff)
              ├─ Settle OK → _finalize_settled: log settle + complete snapshot → status "success"
              ├─ Settle FAILED → log settle_failed → complete(unsettled snapshot)
              │      → 200 status "success_unsettled", payment{settled:false, settle_retry_needed:true}
              └─ Concurrent settle in-flight (effect guard) → 200 status "success_unsettled",
                     payment{settled:false, settle_in_progress:true}  (no settle_failed log)
```

> **#1018 (settlement ordering).** The settle-failed branch used to lie with top-level
> `status:"success"` — releasing the paid resource without a confirmed transfer. It now returns
> honest `success_unsettled` while still delivering the completed work (deliver-then-reconcile).
> Because `verify_payment` doesn't burn credits, a client that re-presents the same
> `payment-signature` replays the completed work (via the `(token+body)` trigger key, so **no double
> LLM run**) and may re-drive the settle. Nevermined's `agent_request_id` is an observability id and the
> facilitator burns on every successful settle, so the re-drive follows the earlier attempt's recorded
> `settle_outcome` (#1408): a settle that may have landed (`unknown`) or a v3 token a refusal consumed is
> never re-driven, and an `unknown` files a `settle_unknown` operator alert. Outcome table and re-drive
> rules: `docs/memory/architecture/execution.md` → "Paid-turn settle outcomes"; rail registry and reconcile runbook: `requirements/security.md` §20.12.
> Durable server-side (stored-credential) retry is a Tier 2 follow-up.

## Flow: Admin Configuration

```
Admin/Owner
    |
    POST /api/nevermined/agents/{name}/config
    + Body: { nvm_api_key, nvm_environment, nvm_agent_id, nvm_plan_id, credits_per_request }
    |
    ├─ _require_write_access()
    │     ├─ _require_agent_exists() → checks Docker + DB → 404 if not found
    │     └─ owner or admin only → 403 otherwise
    ├─ NeverminedOperations.create_or_update_config()
    │     ├─ Encrypt nvm_api_key via CredentialEncryptionService (AES-256-GCM)
    │     └─ Upsert nevermined_agent_config row
    |
    PUT /api/nevermined/agents/{name}/config/toggle?enabled=true
    |
    └─ Agent is now accepting paid requests

Shared User (view-only)
    |
    GET /api/nevermined/agents/{name}/config
    GET /api/nevermined/agents/{name}/payments
    |
    ├─ _require_read_access()
    │     ├─ _require_agent_exists() → checks Docker + DB → 404 if not found
    │     └─ owner, shared, or admin → 403 otherwise
    └─ Returns config (no decrypted key) / payment log
    |
    POST/PUT/DELETE → 403 "Owner access required"
    Frontend shows read-only view with disabled form controls
```

## Flow: Fund an agent with a card (ent#965/#966)

The **buyer** side, beside the paywall above: a person funds one agent with a
card mandate **held by Nevermined**. Nevermined stores the card, holds the
mandate and settles every purchase; Trinity stores the delegation id it was
handed, gives the agent its `NVM_*` keys, reads the budget back live from
Nevermined and revokes the mandate at Nevermined on request.

```
Admin (once per instance)
    PUT /api/nevermined/organization   {org_id, environment, widget_secret, agent_api_key}
    ├─ require_admin
    └─ one AES-256-GCM envelope in nevermined_organization (secrets write-only)

Owner (ent#967 panel)
    POST /api/nevermined/agents/{agent_name}/widget-session      require_person + owner
    ├─ 409 nevermined_not_configured · 422 email_required · rate limit nvm-session
    └─ delegation_slot() → Nevermined POST /api/v1/widgets/session {orgId, email, rawSecret}
       → record_enrollment(agent, person) in Redis, 1 h TTL — cannot be written → 503
         enrollment_unavailable and the session is not handed out
       → 200 {session, environment, org_id}  + Cache-Control: no-store
    (the Nevermined widget enrols the card and creates the delegation in the browser)

    POST /api/nevermined/agents/{agent_name}/delegation  {delegationId, paymentMethodId?, provider?}
    ├─ 409 nevermined_not_configured → rate limit nvm-bind 10/min (before anything upstream)
    ├─ active row exists → 409 delegation_active (no upstream call, no env read/write)
    ├─ no enrollment record for THIS person and THIS agent → 409 enrollment_required
    │     (store unreadable → 503 enrollment_unavailable; never a guess)
    ├─ the id is on record for ANY other agent (active, revoked, deleted agent) → 422
    │     delegation_not_found — the same body as an id Nevermined does not know
    │     (Nevermined's delegation record names no owner, so "exists and is active" says
    │     nothing about whose mandate it is; these two local checks are the authority, and
    │     both run before Nevermined is asked)
    ├─ agent stopped → 409 agent_not_running
    ├─ delegation_slot() → ONE Nevermined GET /api/v1/delegation/{id}/transactions
    │     404 → 422 delegation_not_found · non-active status → 422 delegation_inactive
    │     absent status → bind proceeds (live.status "unknown") · timeout → 503 nevermined_unreachable
    ├─ agent GET /api/credentials/read (.env) — not text (non-UTF-8, read error, image too old
    │     to report absence) → 409 env_unreadable, no row, no write (ent#1073) — → any NVM_API_KEY value in it that is not the
    │     organization's agent key (every line, parsed as the agent's reader parses it,
    │     constant-time) → 409 agent_key_present — no row, no write (R9: Trinity never
    │     overwrites a key it did not write; its own left-behind key passes)
    ├─ insert row (api_key_injected = always true since R9; the column stays as the record of
    │     older or synthetic rows) — partial unique index race → 409 bind_in_progress
    ├─ the id is on record for another agent NOW (two binds of one id racing to two agents
    │     each see the other's row) → delete the inserted row → 422 delegation_not_found
    ├─ re-read .env → agent_env_patch.set_keys(NVM_DELEGATION_ID, NVM_API_KEY, NVM_ENVIRONMENT)
    │     → agent POST /api/credentials/inject (disallowed_paths policy checked)
    │     inject fails → delete ONLY the inserted row by id → 503 agent_unreachable
    ├─ the enrollment record is spent (a failed bind keeps it, so Retry bind works)
    └─ audit nevermined_delegation_bind → 201 {…GET shape, effective: "next_execution", api_key_injected}
       a refusal for want of standing (no enrollment / id held elsewhere) is audited as
       nevermined_delegation_bind_refused {reason, delegation_id}; the response carries no reason

Owner, shared user, or the agent itself (self only)
    GET /api/nevermined/agents/{agent_name}/delegation   uniform 404; agent key: own agent only
    ├─ rate limit nvm-read 30/min; no cache, per-delegation-id single-flight
    ├─ below owner tier (a person the agent is shared with) → 200 {agent_name, configured,
    │     funded, restricted: true, delegation: null, live: null, history: []} — no upstream call.
    │     Owner / admin (assert_agent_owner) and the agent's own key get the full body.
    │     `read_delegation(..., full=)` has no default: a new caller must state the tier.
    └─ 200 {agent_name, configured, funded, restricted: false, delegation, live, history}
          live: every number copied from Nevermined (null when absent — never limit − spent);
          Nevermined down/busy → source "unavailable", status "unknown", numbers null

    DELETE /api/nevermined/agents/{agent_name}/delegation   require_person + owner
    ├─ no active row → 404 no_active_delegation
    ├─ delegation_slot() → Nevermined DELETE /api/v1/delegation/{id}  (2xx/404 = revoked;
    │     else 503/502 and nothing local changes)
    ├─ row revoked_at/by → best-effort env: remove NVM_DELEGATION_ID (+ NVM_API_KEY,
    │     NVM_ENVIRONMENT only if a bind introduced them); agent down → env_removed:false + env_note;
    │     .env not text → env_removed:false, file untouched, env_note "env_unreadable — …" (ent#1073)
    │     (the delegation id left behind is inert; the organization's agent key is live until the
    │     next bind rewrites it or a person removes it)
    └─ audit nevermined_delegation_revoke → 200 {revoked, delegation_id, env_removed, env_note}
```

The delegation gate (`NEVERMINED_DELEGATION_MAX_INFLIGHT`, default 4) is its own
semaphore: a polling panel can never hold a slot the paid-chat verify/settle
path needs.

## Flow: Spending panel and organization form (ent#967)

Frontend only; every call is one of the ent#966 routes above. Nevermined holds
the card and the mandate; the panel shows Nevermined's card form and records
the mandate id Nevermined returns.

```
Settings › Integrations (admin)  components/settings/NeverminedOrganizationPanel.vue
    GET /api/nevermined/organization → configured / not configured (never a secret)
    Save → PUT {org_id, environment, widget_secret?, agent_api_key?}
           not configured: both secrets required · configured: an empty field is omitted (kept)
           environment change → ConfirmDialog; Cancel resets the select
    Remove → ConfirmDialog (danger) → DELETE · 409 delegations_active names the count

Agent › Payments  components/NeverminedSpendingPanel.vue  (rules: utils/neverminedSpending.js)
    GET …/delegation → loading | failed | not_configured | not_funded | funded | funded_unavailable
    not_funded + owner + running → Enroll
      POST …/widget-session → unwrapSession → NeverminedWidgets.initialize (SDK 1.80.0, dynamic import)
        → hasValidSession (one re-mint) → delegations.setupCard
           inline in a stable slot (≥ 440 px) | SDK fullscreen overlay (narrower; Esc closes)
        never booted in 8 s → fallback offer · frame-src CSP violation → offer ("browser blocked")
        booted, not ready in 15 s → InlineError naming the widget key's allowed origins (no offer)
      onSuccess {result, handle} → pending persisted (sessionStorage nvm-pending:<agent>)
        → POST …/delegation → 201 renders FUNDED (no re-read) → handle.close() → destroy
        refused → pending kept; Retry bind (same ids, form not remounted);
                  429/503 → Retry bind disabled for Retry-After seconds
    fallback "Continue on Nevermined" → fresh widget-session → nonce (sessionStorage nvm-redirect:<agent>)
        → embed.nevermined.app/cards/setup?sessionToken&returnUrl=<origin>/agents/<name>&state&provider=stripe
    redirect return (?paymentMethodId&delegationId&state; AgentDetail maps it to the Payments tab)
        → state = this tab's nonce (≤ 30 min) → bind as above; else "Nothing was bound"
        → router.replace strips the three keys (explicit undefined), tab untouched
    funded → Nevermined's live numbers; Revoke → ConfirmDialog → DELETE → env_note verbatim → re-read
```

CSP: `frame-src` lists `https://embed.nevermined.app`; `connect-src` lists both
Nevermined API hosts (the SDK refreshes its session with a browser fetch). Both
header copies (`vite.config.js`, `security-headers.conf`) are pinned equal by
`tests/unit/cspMirrors.spec.js`; `Permissions-Policy: payment=()` stays.

## Files

### Backend
| File | Purpose |
|------|---------|
| `src/backend/db/nevermined.py` | `NeverminedOperations` — config CRUD + payment log |
| `src/backend/services/nevermined_payment_service.py` | `NeverminedPaymentService` — SDK verify/settle |
| `src/backend/routers/paid.py` | Public paid endpoint (`/api/paid/`) — the HTTP shape over `paid_turn_service` since ent#679 |
| `src/backend/services/paid_turn_service.py` | **The one paid-turn orchestrator** (ent#679): verify → dedup gate → execute → settle, with the #1018 branches. Shared by the paid door and the A2A inbound door; takes every collaborator as a parameter and imports none |
| `src/backend/services/a2a_payment_gate.py` | The A2A-shaped adapter over it (ent#679) — token extraction, the 402/403 bodies, the payer's Task. Flow: [a2a-inbound-server.md](a2a-inbound-server.md) |
| `src/backend/services/a2a_card_service.py` | `with_payment_extension` — a priced agent's A2A card declares its plan (ent#679) |
| `src/backend/routers/nevermined.py` | Admin config endpoints (`/api/nevermined/`), `_require_agent_exists()` guard |
| `src/backend/utils/public_url.py` | `public_base_url` — the ONE externally-reachable origin helper: same-host for both 402 doors, `configured_wins=True` for the agent card (#3215, review I3) |
| `src/backend/db_models.py` | Pydantic models for config, payment result, payment log |
| `src/backend/db/schema.py` | Table definitions |
| `src/backend/db/migrations.py` | Migration #23 |
| `src/backend/database.py` | Delegate methods |
| `src/backend/routers/nevermined_delegation.py` | Card delegation routes (ent#966): organization, widget session, bind/read/revoke |
| `src/backend/services/nevermined_delegation_service.py` | Nevermined upstream calls under `delegation_slot()`, bind/revoke orchestration, live read-back |
| `src/backend/services/agent_env_patch.py` | Set/remove keys in an agent `.env` without touching other lines |
| `src/backend/db/nevermined_delegation.py` | `NeverminedDelegationOperations` — organization envelope + `agent_delegations` rows |
| `src/backend/migrations/versions/0102_nevermined_delegations.py` | Alembic revision (SQLite: `nevermined_delegations` in `migrations.py`) |

### Frontend
| File | Purpose |
|------|---------|
| `src/frontend/src/components/NeverminedPanel.vue` | Payments tab component |
| `src/frontend/src/components/NeverminedSpendingPanel.vue` | Payments tab › Spending: enroll a card with Nevermined, bind, retry, revoke (ent#967) |
| `src/frontend/src/utils/neverminedSpending.js` | The panel's pure rules: state, recovery by code, money, redirect URL + nonce, copy |
| `src/frontend/src/components/settings/NeverminedOrganizationPanel.vue` | Settings › Integrations: the instance's Nevermined organization (admin) |
| `src/frontend/src/views/AgentDetail.vue` | Tab registration |

### MCP
| File | Purpose |
|------|---------|
| `src/mcp-server/src/tools/nevermined.ts` | 6 MCP tools (4 provider-side, 2 card-mandate — ent#966) |
| `src/mcp-server/src/client.ts` | API methods |
| `src/mcp-server/src/server.ts` | Tool registration |

## Database Tables

- **nevermined_agent_config** — Per-agent config with encrypted `NVM_API_KEY`
- **nevermined_payment_log** — Audit trail of verify/settle/reject/settle_failed actions
- **nevermined_organization** — Singleton (`id='default'`): `org_id`, `environment`, encrypted envelope `{widget_secret, agent_api_key}` (ent#966)
- **agent_delegations** — One row per binding: `delegation_id`, `payment_method_id`, `provider`, `environment`, `api_key_injected`, `created_by/at`, `revoked_at/by`, `agent_deleted_at`. Partial unique index: one active row per agent (`revoked_at IS NULL AND agent_deleted_at IS NULL`); rows KEEP on agent delete (ent#966)

## API Endpoints

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| `POST` | `/api/paid/{agent_name}/chat` | x402 | Paid chat (402/403/200/409). Accepts `Idempotency-Key` (#1018); settle-fail → `success_unsettled` |
| `GET` | `/api/paid/{agent_name}/info` | None | Payment info |
| `POST` | `/a2a/{agent_name}` | x402 **or** Trinity key | The A2A inbound door (ent#679). A resolved Trinity principal runs free, exactly as before; an anonymous caller is charged when the agent is both A2A-exposed and payments-enabled — same 402 bytes, same settle logic, `resource.url` on this door. See `requirements/mcp.md` §32.6 |
| `POST` | `/api/nevermined/agents/{name}/config` | JWT (owner) | Configure |
| `GET` | `/api/nevermined/agents/{name}/config` | JWT (shared+) | Read config |
| `DELETE` | `/api/nevermined/agents/{name}/config` | JWT (owner) | Remove config |
| `PUT` | `/api/nevermined/agents/{name}/config/toggle` | JWT (owner) | Enable/disable |
| `GET` | `/api/nevermined/agents/{name}/payments` | JWT (shared+) | Payment history |
| `GET` | `/api/nevermined/settlement-failures` | Admin | Failed settlements |
| `GET`/`PUT`/`DELETE` | `/api/nevermined/organization` | Admin | The instance's Nevermined organization (ent#966); secrets write-only; 409 `delegations_active` guards environment change, key rotation and delete |
| `POST` | `/api/nevermined/agents/{agent_name}/widget-session` | Person + owner | Mint a Nevermined widget session for the signed-in person; `Cache-Control: no-store` |
| `POST` | `/api/nevermined/agents/{agent_name}/delegation` | Person + owner | Bind the Nevermined delegation (201); 409 `delegation_active` / `bind_in_progress` / `agent_not_running` / `enrollment_required`; needs this person's card step for this agent, and an id no other agent has held |
| `GET` | `/api/nevermined/agents/{agent_name}/delegation` | JWT (shared+), agent key self only | Binding + live budget from Nevermined for the owner, an admin and the agent's own key; `funded` only (`restricted: true`) for anyone else with access; `agent_name` in every shape; uniform 404 |
| `DELETE` | `/api/nevermined/agents/{agent_name}/delegation` | Person + owner | Revoke the mandate at Nevermined, then the row and the agent's `NVM_*` keys |
| `POST` | `/api/nevermined/retry-settlement/{log_id}` | Admin | Honest **501** (#1018) — server-side retry unsupported (token not stored); client re-presents `payment-signature`. Durable retry = Tier 2 follow-up |

## MCP Tools

| Tool | Description |
|------|-------------|
| `configure_nevermined` | Set up payment config. The route takes a signed-in session, so the tool is listed to no MCP key (trinity-enterprise#719) |
| `get_nevermined_config` | Read config (no key) |
| `toggle_nevermined` | Enable/disable. Listed to a person's own user-scoped key only (trinity-enterprise#719) |
| `get_nevermined_payments` | Payment history |
| `get_agent_spending` | What the agent can still spend from its Nevermined card mandate — live from Nevermined; agent keys own agent only (ent#966) |
| `revoke_agent_delegation` | Revoke the agent's Nevermined card mandate — owner or admin, as a person; listed to a person's own user-scoped key only, so agent and system sessions are not shown it (ent#966, trinity-enterprise#719) |

## Error Handling

| Error Case | HTTP Status | Where |
|------------|-------------|-------|
| Agent not found (Docker + DB) | 404 | `_require_agent_exists()` in all config/payment endpoints |
| No access to agent | 403 | `_require_read_access()` |
| Not owner/admin | 403 | `_require_write_access()` |
| Config not found | 404 | GET/DELETE/toggle config endpoints |
| Missing payment-signature | 402 | `/api/paid/{name}/chat` |
| Invalid payment token | 403 | `/api/paid/{name}/chat` (before the idempotency gate — a 403 never consumes a key) |
| In-flight duplicate paid request | 409 | `/api/paid/{name}/chat` idempotency gate (#1018) |
| Settle not completed, retry may settle | 200 `success_unsettled` + `settle_retry_needed: true`, `settle_outcome` | `/api/paid/{name}/chat` — honest status, work delivered (#1018, #1408) |
| Settle outcome unknown | 200 `success_unsettled` + `settle_outcome: unknown`, `settle_retry_needed: false`; A2A code `settle_unknown`; `settle_unknown` log row + operator item | never retried or re-driven (#1408) |
| Settle refused, final (v3 refused, token spent) | 200 `success_unsettled` + `settle_retry_needed: false`; A2A code `settle_refused` | unpaid turn (#1408) |
| Concurrent settle in progress | 200 `success_unsettled` + `settle_in_progress` | effect guard (#1084/#1018) |
| Server-side settlement retry | 501 | `/api/nevermined/retry-settlement/{log_id}` — token not stored (#1018) |
| SDK not installed | 501 | `_check_sdk()` |

## Plan scheme resolution (#3215)

A Nevermined plan is paid in crypto or by card, and the x402 requirements must
say which: the facilitator is POSTed the requirements document verbatim, so
`accepts[0].scheme` is the only channel the scheme travels through. Passing none
meant the SDK's `nvm:erc4337` default, and every fiat plan's token was rejected.

| Call site | Scheme comes from | Why |
|---|---|---|
| 402 body (paid door, A2A door), `GET /api/paid/{name}/info` | `resolve_plan_scheme` → `plans.get_plan` | No token exists yet. `/info` is the card's `paymentInfoUrl`, so it must advertise the same scheme as the 402 it replaces |
| `verify_payment`, `settle_payment` (incl. the detached re-settle and the `tasks/get` re-verify) | `scheme_from_token` → the token's own `accepted.{scheme,network,planId}` | Zero network calls on the money path, and a settle re-driven hours after its verify is byte-stable with it. Allow-listed (SDK scheme + `SupportedNetworks`) and plan-id-checked, because it is caller-supplied |

Fallback chain, in order: token → plan → `default_plan_scheme(environment)` (the
pre-#3215 document). Trinity parses the plan itself with the SDK's own keys
(`registry.price.isCrypto`, `metadata.plan.fiatPaymentProvider`), parity-tested
against `payments_py.x402.resolve_scheme` — the SDK swallows every lookup failure
at DEBUG and returns crypto, so a card plan silently stayed unpayable with nothing
in Trinity's logs. Trinity logs a WARNING once per negative window instead.

The lookup is cached per `(environment, plan_id)` — not `plan_id` alone, which is
the SDK's cache and would let a sandbox answer serve a live request — positive
300 s, negative 30 s, with per-key single-flight futures (50 cold 402s cost one
`get_plan`) and stale-while-revalidate. The erc4337 environment→network map stays
an explicit frozen literal pinned by a golden test, so a payments-py bump (#3216)
cannot move a live agent's network silently.

## Public origin for `resource.url` (#3215)

`utils/public_url.py::public_base_url(request, configured=, frontend_url=,
configured_wins=)` is the single owner — ONE module, one upgrade rule, two
precedences, because the card and a 402 are different kinds of document.

**Each 402 is minted for the origin the caller actually used** (the default, and
unchanged for the paid door, the A2A door and `/info`): an x402 token is minted
and facilitator-verified against `resource.url`, so a 402 quoting any other
origin mints a token for a URL the client never calls. Precedence: the configured
public origin (Settings `public_chat_url` → `PUBLIC_CHAT_URL` → `FRONTEND_URL`)
**only when its host equals the request host** (a caller on a private host must
not be redirected to a public one whose narrow tunnel may not route the path),
else the request host with an https **upgrade** — never a downgrade — from the
**raw** `X-Forwarded-Proto` header.

**The agent card advertises the configured public origin** (`configured_wins=True`
on both card routes — unchanged from before #3215). A card is a discovery
document, not a minted token: whoever fetched it republishes it to buyers
elsewhere, and the `get_agent_a2a_card` MCP tool proxies the card route from
`backend:8000`, so a same-host card would advertise an internal host to every
external buyer. Only when nothing is configured does the card fall back to the
request host, on the same upgrade-only rule as the doors. The two cannot
disagree where it matters: a buyer that follows the card arrives on the
configured host, so the 402 it then meets is minted for that very host.

Raw, not `request.url.scheme`: `docker-compose.prod.yml` / `.hosted.yml` override
the image `command:` and drop the Dockerfile CMD's `--proxy-headers
--forwarded-allow-ips=*`, so uvicorn applies no forwarded headers there at all.
The frontend `nginx.conf` `$fwd_proto` map stops that hop clobbering an upstream
`https` with its own always-`http` `$scheme`. Restoring the uvicorn flags is a
trust change (`--forwarded-allow-ips=*` would let any agent on the agent network
spoof `X-Forwarded-For` into every per-IP limiter) and is deliberately deferred.

## Configuration (operator knobs)

All four are env-only and read at import, so a change needs a backend restart.

| Variable | Default | What it bounds |
|----------|---------|----------------|
| `NEVERMINED_MAX_INFLIGHT` | `8` | Fleet-wide ceiling on **concurrent** facilitator calls. Every verify and settle attempt runs on the default thread executor, so a slow facilitator would otherwise hold backend threads for the whole fleet. Deliberately fleet-wide rather than per agent — the thread pool is a platform resource — and a priced agent's public URL needs no credential to make the backend dial out, so per-IP rate limiting cannot supply this bound (it has to hold *across* IPs). |
| `NEVERMINED_FACILITATOR_WAIT_SECONDS` | `5.0` | How long a call waits for a free slot before giving up. Bounded because the caller is holding an HTTP request open: "busy, retry" is an honest answer, an unbounded queue is not. A refused call never reaches the facilitator, so it burns nothing. |

| `NEVERMINED_PLAN_LOOKUP_TIMEOUT_SECONDS` | `5.0` | How long one plan-scheme lookup may take, and how long a follower waits on an in-flight one. The 402 door is anonymous, so the caller is holding an HTTP request open on an outbound call Trinity does not control. A timeout serves the fallback chain, never a 500. |
| `NEVERMINED_PLAN_LOOKUP_MAX_INFLIGHT` | `2` | Concurrent plan lookups, on a gate of their own. Never a facilitator slot: `asyncio.wait_for` does not cancel the worker thread (and `get_plan` has a `(10, 30)` s requests timeout), so a timed-out lookup holding a facilitator slot would release it while the thread lingered — and an anonymous 402 flood could starve paying verify/settle. |

The gate is one semaphore **per event loop** (`_FACILITATOR_GATES`, keyed weakly
on the running loop): a module-level semaphore would bind whichever loop first
contended on it, which in a test suite is whichever test ran first, while in
production there is one loop per worker and the bound is per worker.

## Isolation Guarantees

1. All changes are additive — no existing code paths modified. (ent#679 is the
   one exception and deliberately behaviour-preserving: `routers/paid.py`'s
   orchestration moved into `services/paid_turn_service.py` so the A2A door
   could share it rather than grow a second copy of the #1018 branches. The
   paid door's three existing test files are the net and were not edited.)
2. Lazy SDK imports — `payments-py` never imported at module level
3. Graceful degradation — 501 if SDK not installed
4. No foreign key constraints to existing tables
5. Independent failure domain — bugs affect only `/api/paid/` and `/api/nevermined/`

## Related Flows

- **Guards**: [effect-idempotency.md](effect-idempotency.md) — `settle_payment_once` is wired through `effect_guard` on the `payment:{agent_request_id}` scope so a *concurrent same-id* settle cannot double-charge (`agent_request_id` is a Nevermined observability id, not a provider exactly-once token — a fresh-id retry's residual is tracked by #1408); preserves the existing terminal-turn no-settle guard (#1084).
- **Trigger idempotency**: [idempotency-keys.md](idempotency-keys.md) — the paid boundary is a wired `Idempotency-Key` boundary (Invariant #18, #1018). Trigger dedup (`derive_payment_key`, `(token+body)` scope `agent:{name}`) composes with the `payment:{agent_request_id}` effect guard above.

## Change History

| Issue | Change |
|-------|--------|
| ent#966 | **Fund an agent with a card.** Nevermined organization (admin), widget-session mint, bind/read/revoke of one card mandate per agent (Nevermined holds the card and the mandate; Trinity stores the delegation id and injects `NVM_DELEGATION_ID`/`NVM_API_KEY`/`NVM_ENVIRONMENT`), its own `delegation_slot()` gate, MCP `get_agent_spending` / `revoke_agent_delegation`. Tables `nevermined_organization` + `agent_delegations` (Alembic `0102`). Requirement: `requirements/public-access.md` §23.8 |
| [#3215](https://github.com/abilityai/trinity/issues/3215) | Card (fiat) plans are payable: the plan's x402 scheme reaches the facilitator (token-derived on the money path, plan-derived for the 402 and `/info`); one shared public origin for `resource.url` with an `X-Forwarded-Proto` upgrade and the nginx `$fwd_proto` map; the A2A reply Task mirrors its x402 metadata onto the top-level `metadata` |
| #1018 | **Settlement-ordering / honest status.** Settle-fail → `success_unsettled` (was lying `"success"`); concurrent effect-guard settle → `settle_in_progress:true`; wired `Idempotency-Key` keyed on `(payment-signature ∥ message)` with in-flight-409 / settled-verbatim-replay / unsettled-re-drive-and-converge (`_finalize_settled` + `upgrade_snapshot`); `fail()` on 403/exception/failed paths; stop leaking the body on `failed` executions (keep it on `cancelled`); `/retry-settlement` stub → honest 501. Tier 2 durable stored-credential retry split to a follow-up. |
| ent#679 | **The same paywall on the A2A door.** `paid.py`'s 402/verify/settle orchestration extracted to `services/paid_turn_service.py` (behaviour-preserving) and reused by `POST /a2a/{name}`; metadata-first token carriage with the `payment-signature` header as deprecated fallback; the priced agent's A2A card declares its plan; `credits_per_request` accepts **0** for a duration plan (a negative is still a named 422). No migration. Requirement: `requirements/mcp.md` §32.6. |
| #1084 | `settle_payment_once` + `effect_guard` on `payment:{agent_request_id}` (local exactly-once + receipt replay). |
| #679 | Cancelled turn must NOT settle (charge-on-cancel money bug). |
| NVM-001 | Initial x402 integration (2026-03-04). |
