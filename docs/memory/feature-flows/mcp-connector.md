# Per-Agent MCP Connector (ent#46; OSS-core since #118)

Expose one agent as a per-agent MCP connector: an end user adds it to their AI
client (Claude Code, Cursor, Claude Desktop) in one line, and the agent's
`user_invocable` playbooks become MCP tools. The agent holds all credentials
server-side; only a scoped, revocable key reaches the client.

Shipped entitlement-gated in v0.8.0 (`mcp_connector`); **relocated into OSS core
by #118** — the router/service/db moved from the private enterprise submodule into
the public repo and the entitlement gate was dropped front and back. Part B
(email-auth onboarding, #848) is deferred pending design sign-off.

## Layers

| Layer | File | Notes |
|-------|------|-------|
| Router | `src/backend/routers/connector.py` | `/api/agents/{name}/connector*`, mounted unconditionally in `main.py` (no `requires_entitlement`) |
| Service (pure) | `src/backend/services/connector_service.py` | `build_snippets`, `resolve_exposed_playbooks`, `connector_name`; `fetch_live_playbooks` (`:108`) reads the agent's list through `services/agent_skills_listing.py::fetch_live` (trinity-enterprise#754: the one proxy, which also refreshes the agent's last-known list; HTTP mapping unchanged — [skills-tab.md](skills-tab.md)) |
| DB | `src/backend/db/connector.py` (`ConnectorOperations`) | config CRUD + key mint/regenerate/revoke; facade delegators on `database.py` (`db.get_connector_config`, …) |
| Models | `src/backend/models.py` | `ConnectorConfigUpdate/Status/KeySecret/Playbook/ClientSnippet` (Invariant #14) |
| MCP tools | `src/mcp-server/src/tools/connector.ts` | `list_playbooks` / `run_playbook` / `ask` / `get_result` — `connectorOnly` `canAccess` (already OSS). Long runs: Part C |
| Auth fence | `src/backend/dependencies.py` | `_enforce_connector_scope` / `_reject_connector_principal` — edition-agnostic (already OSS) |
| UI | `components/ConnectorChannelPanel.vue` + `ExposedToolsPanel.vue` | in Settings › Integrations (`IntegrationsPane.vue`, ent#340), un-gated (#118). Copy says "skills" since trinity-enterprise#754 ("Exposed skills", "its skills become tools"); `exposed_playbooks`, `list_playbooks` and `run_playbook` keep their names. Each row is two lines (trinity-enterprise#584): the checkbox, the full `/name` on one line and its badges, then the description on one line, both cut with … and whole on hover, "No description yet" in italic |
| UI (2nd surface) | `components/McpExposedPanel.vue` "Connect an external client" section | #1575: one-click **Copy connection config** on the #846 Expose-via-MCP panel (Settings tab), shown when `mcp_exposed` is on. Reuses the SAME connector endpoints (`GET/POST/DELETE /connector[/key]`) + `ExposedToolsPanel` picker — mint-or-reuse the scoped key, copy the `.mcp.json` (with the live key embedded, via `utils/clipboard.copyToClipboard`), regenerate/revoke. No new backend/key/endpoint. Copy-once secret: an existing key re-copies the placeholder config and offers "Regenerate & copy" for a fresh live key |
| UI (runtime) | `utils/connectorRuntime.js` | An OpenCode agent refuses every visitor's turn whatever the visitor switch says (`turn_scope.require_owner_tier`, reason `visitor_cannot_run_on_runtime`), and a connector key's turn is a visitor's, the owner's own key included. Both panels above take the agent's `runtime` (`AgentDetail` → `IntegrationsPane`) and on `opencode` show the note `connectorKeyRefusedNote` in place of the visitor note: keys do not work here, and the owner or an admin uses the agent from an outside app as themselves (signing in where the instance offers it, else their own MCP API key). The controls that make or hand out a key are disabled with the reason (`Generate connector key`, `Regenerate`, `Copy connection config`, `Copy config`, `Regenerate & copy`); `Revoke`, the connector switch and the address stay. `ShareAddress.vue` (`shareRefusedOn`) says on Gemini CLI, Codex and OpenCode that the owner and admins can sign in and that a share alone is not enough there (a share-only person is refused by `turn_scope.require_owner_tier`; owner and admin are owner tier), and the revoke notice names only them. The refusal lives in the agent image, so there is no backend field to read: the runtime is the key. Tests: `connectorChannelPanel.mount.spec.js`, `mcpExposedPanelExternalAccess.spec.js`, `channelsPane.mount.spec.js`, `shareAddress.mount.spec.js` |

## Endpoints (all under `/api/agents`)

| Method | Path | Auth | Purpose |
|--------|------|------|---------|
| GET | `/{name}/connector` | `OwnedAgentByName` | Owner status: enabled, allow-list, `has_key`, `key_prefix`, `mcp_url`, snippets (placeholder key), `sign_in` (the addresses where a person can sign in; `null` without a sign-in provider) |
| PUT | `/{name}/connector` | `require_person` + `OwnedAgentByName` | Set enable + `exposed_playbooks` (or `expose_all_playbooks` to clear the allow-list) |
| POST | `/{name}/connector/key` | `require_interactive` + `OwnedAgentByName` | Mint/regenerate the scoped key — **secret returned once**; auto-enables; snippets embed the real key. Atomic delete-old + insert-new (single-active-key invariant) |
| DELETE | `/{name}/connector/key` | `require_person` + `OwnedAgentByName` | Revoke all connector-scoped keys (idempotent) |
| GET | `/{name}/connector/playbooks` | `AuthorizedAgentByName` (accepts a `scope='connector'` key) | Effective exposed playbooks the connector advertises |
| GET | `/{name}/connector/receipt?key=` | `AuthorizedAgentByName` (accepts a `scope='connector'` key) | Which run the caller's own chat idempotency key names: `{state, execution_id}`. A read of the claim; starts nothing (Part C) |

## Key + policy

- **Scoped key**: a row in the OSS `mcp_api_keys` table with `scope='connector'`,
  `agent_name` bound. Generated/hashed via `McpKeyOperations` so
  `validate_mcp_api_key` recognizes it. The OSS auth fence fences a connector key
  to exactly `POST /{agent}/chat` + `GET /{agent}/connector/playbooks`, `/receipt` and
  `/result` — it cannot reach owner ops or any other agent.
- **One switch, with or without a key (trinity-enterprise#1753).** `enabled` turns the
  connector on for everybody: people who sign in (Part E) and holders of a key. The panel
  shows it, the address to share and the skill list whether or not a key exists, and
  revoking the key leaves the connector on and says so. Off refuses a key on every route it
  has, the chat included (`connector_service.refuse_key_while_off`, 403
  `Connector is disabled for this agent`); a sign-in gets the uniform 404 of its fence.
- **An agent that is not up has a name (trinity-enterprise#1753).** The chat route and the
  playbook list set `X-Trinity-Error-Code: agent_not_running` or `agent_starting`, with the
  status, body and `Retry-After` they had. A 503 alone is also a run that started and
  failed.
- **Allow-list** (`enterprise_connectors.exposed_playbooks`, JSON array; NULL ⇒ all
  `user_invocable`): `resolve_exposed_playbooks` drops `user_invocable:false`
  unconditionally (even if explicitly listed); `automation:gated` is passed through
  as advisory metadata (not a filter). Each `description` goes through
  `skill_packaging.clean_description` here (trinity-enterprise#584): blank or
  whitespace → `null`, and a non-text value from an older agent image can no longer
  fail `ConnectorPlaybook` and empty the list.

## Schema / migration

`enterprise_connectors` (one row per agent: `enabled`, `exposed_playbooks`,
`created_at`, `updated_at`). The name is **kept from the enterprise era** so an
existing enterprise install adopts its data with zero migration (`CREATE TABLE IF
NOT EXISTS` on the same name — no data copy, no duplicate-table drift). Dual-track:
SQLite `db/migrations.py:enterprise_connectors_table` + Alembic
`0015_enterprise_connectors`; DDL in `db/schema.py`, MetaData in `db/tables.py`;
delete/rename cascade via the `enterprise_connectors` `AGENT_REF`. The enterprise
Alembic `0006_mcp_connector` is neutralized to a no-op (its descendant
`0007` keeps the chain).

## Part B — inline email auth (#848)

An external user on the agent's `agent_sharing` allow-list signs in from their MCP
client with the 6-digit email code and uses the connector **without a pre-minted
key**. Flag-gated `MCP_INLINE_AUTH_ENABLED`, **default OFF**. Requirements: `docs/memory/requirements/mcp.md` §7.6.

**Being replaced by Part E** where a sign-in provider is registered. An address that offers
sign-in answers a call without a credential with the browser sign-in, so this one never
opens there; the panel says so and shows no keyless setup for such an address.

```
MCP client (no key in config)
  │  no Authorization header
  ▼
mcp-server authenticate()            server.ts
  │  flag ON → truthy anonymous sentinel {scope:"anonymous", sessionId}
  │  flag OFF → throw (pre-#848 behaviour)
  │  INVALID key → throw either way
  ▼
tools advertised: request_login, verify_login, list_playbooks, run_playbook, ask, get_result
  │  (identical before AND after login — NOT because the list is frozen: FastMCP
  │   re-filters live sessions on addTool/removeTool, which the #846 reconciler
  │   fires every ~20s, so a login-keyed gate would flip non-deterministically)
  ▼
request_login({email})               tools/auth.ts
  │  POST /api/internal/mcp-auth/request   (X-Internal-Secret)
  │  backend: email-login switch → known-address check → create_login_code → fire-and-forget email
  │  ALWAYS one constant 202 body; no audit row
  ▼
verify_login({code})                 tools/auth.ts
  │  POST /api/internal/mcp-auth/verify
  │  backend: rate limits → email-login switch → verify_login_code → get_or_create_email_user (role=user, #314)
  │           → resolve_accessible_agents → audit login_success/failed
  │  returns {verified, username, agents[]} — NO credential
  ▼
session upgraded IN PLACE (same object FastMCP holds)
  verifiedEmail / userEmail / userId / agents set; scope STAYS "anonymous"
  ▼
list_playbooks / run_playbook / ask  tools/connector.ts
  │  agent = explicit arg, or the sole available one
  │  POST /api/internal/mcp-auth/{playbooks,chat}
  ▼
backend re-gates EVERY call: email_has_agent_access(agent, email) AND connector enabled
  → uniform 403 otherwise; chat runs through TaskExecutionService (triggered_by="mcp")
```

`run_playbook` sends `/<name> <input>` (trinity-enterprise#751; it used to send the prose
`Please run the "<name>" playbook.`), so a playbook marked "requires approval" is
recognised by the skill gate and the call answers `pending_approval` or a named refusal
instead of running ([skill-gate.md](skill-gate.md)). Both caller tiers read that answer the
same way: the inline (email) tier's `inlineConnectorChat` checks the gate result before its
own 403 / non-2xx handling, so a refusal keeps its named code (trinity#3274).

**Keyless setup (AC6).** With the flag on, the owner shares the agent WITHOUT minting
a key — the collaborator drops in a keyless config and signs in by email. The connector
panel surfaces this ("Share without a key — sign in by email") whenever
`ConnectorStatus.inline_auth_available` is true, alongside the keyed setup; the same
`connector_service` builds both variants (`build_keyless_snippets` → `_client_snippets`
with no key) so they cannot drift. The `.mcp.json` a collaborator pastes is simply the
keyed block minus the `Authorization` header:

```json
{ "mcpServers": { "trinity-<agent>": { "type": "http", "url": "<mcp_url>" } } }
```

Then `request_login("me@example.com")` → `verify_login("123456")` in the client. The
keyless config is offered ONLY when `MCP_INLINE_AUTH_ENABLED` is on — an anonymous MCP
session is rejected otherwise, so a keyless config would not connect.

**Why a session and not a minted key** (§7.6): every other channel binds a verified
email server-side and hands the user nothing. The cost is that a FastMCP session is
per-connection, so a client restart requires signing in again.

**How the session survives the next request (#2035).** "Upgraded IN PLACE" above is
necessary but not sufficient, and #848 shipped believing it was sufficient. Streamable
HTTP is discrete POSTs: `mcp-proxy` re-runs `authenticate` on **every** one and then calls
`FastMCPSession#updateAuth`, which is `this.#auth = auth` — replace, not merge. A callback
minting a fresh anonymous context per request therefore discarded each login before
anything could read it, so `verify_login` reported success and the next tool call answered
`login_required`. The fix returns the **same object** for the same transport session, from
a store keyed on `Mcp-Session-Id`:

```
POST #1  initialize          no session id yet  → fresh context, NOT stored
POST #2  request_login       Mcp-Session-Id: S  → store.resolve(S) → ctx  (pendingEmail written)
POST #3  verify_login        Mcp-Session-Id: S  → store.resolve(S) → SAME ctx (verifiedEmail written)
POST #4  list_playbooks      Mcp-Session-Id: S  → store.resolve(S) → SAME ctx → authorized
```

Three properties hold it in place, each with its own test:

- **Anonymous tier only.** The store is consulted solely inside the no-`Authorization`
  branch; a keyed session re-validates its key with the backend on every request. Memoizing
  those too would let `Mcp-Session-Id` stand in for a key never presented. Pinned
  structurally by `src/inline-auth-scope.test.ts` (one call site, inside that branch) and
  behaviourally by the keyed cases in `src/inline-auth-transport.test.ts`.
- **Bounded and expiring.** 30 min idle / 4 h absolute, 10 000-entry cap, oldest-first.
  Expiry is the only exit — there is no `logout` tool and no usable disconnect signal, since
  the SDK's `close()` only aborts the SSE stream and the session-ending DELETE comes solely
  from the opt-in `terminateSession()`. Note for users: `/clear` in an MCP client resets the
  conversation, **not** the transport session — it does not log you out.
- **The session id is a credential.** Serve the MCP port over **TLS only** with this flag
  on, and do not log or display the id: `src/log-redaction.ts` truncates the copies the
  bundled `mcp-proxy` writes, and `McpAuthContext.sessionId` is a separate random id so the
  value in logs and rate-limit keys is not the one that grants access.

Tested where it can actually fail: `src/inline-auth-transport.test.ts` drives a real
`StreamableHTTPClientTransport` across separate POSTs. #848's 30 tests were all
handler-level — they invoke `execute` with a context the test owns, so the object is never
swapped and this bug class is invisible by construction. That is why it shipped green.

**Two invariants worth not breaking:**

- **`scope` stays `"anonymous"` after login.** The session still holds no API key
  and must never satisfy `operatorOnly`. Pinned by `src/inline-auth.test.ts`.
- **`session.agents` is not the authorization boundary.** It exists to default the
  single-agent case and to name alternatives in errors. The backend re-gates every
  call, so a stale or tampered list cannot widen access.

**Enumeration safety.** `request_login` returns one byte-identical body across
known / unknown / malformed / rate-limited / backend-threw, and writes no audit row
— wording, status, latency or an audit entry would each be an oracle for "is this
address registered" (#186). `verify_login` failures are uniform; the three denial
reasons at the data gate (no access / connector disabled / no such agent) share one
403 body (Invariant #8).

**Backend surface** (`routers/mcp_auth.py` → `services/mcp_auth_service.py`; no new
tables, reuses `email_login_codes`). The internal secret authenticates the *caller*,
never the action — which does mean `INTERNAL_API_SECRET` can act as any verified
email, so it stays as sensitive as the rest of the internal surface.

**Deferred:** an explicit "request access to agent X" affordance. The per-call gate
returns a flat 403 rather than writing an `access_requests` row, because that gate
runs per tool call and would otherwise be a spam vector (§7.6).

**Turn tier (abilityai/trinity-enterprise#1625):** after the per-call gate, `dispatch_chat` asks
`turn_tier_service.door_match(db, agent, email)` and stamps the account as
`source_matched_user_id` on the row it creates in advance (`create_chat_execution`, Part C
below), the row the turn is rated from (owner or admin `owner`, a shared person
`(share, person, uid)`); it passes the same account to the dispatch. The gate already
requires access and sign-in creates the account, so every keyless caller is matched and a
shared caller has no shell. A failing lookup answers `502` before the row exists and
dispatches nothing. The request body cannot name the
account (`McpInlineChatRequest` has no such field; the email is the MCP session's,
bound at `verify_login`). A person signed in to the MCP server itself (requirements
`mcp.md` §7.9) does not come through here: the backend knows that caller as an account.

## Part C — a run longer than the tool call (trinity-enterprise#1412)

An MCP client gives a tool call about half a minute. The MCP server therefore waits
`MCP_CHAT_TIMEOUT_MS` (25 s) for `run_playbook` / `ask`, while the backend keeps the run
going for minutes. A long run answers a **receipt** that names the run, and a repeat of
the same call starts nothing. Both sign-in paths get the receipt and the retry key; they
differ on a gated playbook (below). Requirements:
`docs/memory/requirements/mcp.md` §7.5.

```
run_playbook / ask                         tools/connector.ts  dispatchChat
  │  key = ConnectorRetryKeys.keyFor(caller, agent, message)
  │        one random key per call, kept in this process until the call's
  │        answer has been handed over (24 h, 5000 entries at most)
  ▼
connector key:  POST /api/agents/{agent}/chat            Idempotency-Key: <key>
email session:  POST /api/internal/mcp-auth/chat         {…, idempotency_key}
  │  backend claims (scope, key), creates the row, records the row's id on the
  │  claim, dispatches
  ├─ answered in time ─────────────► the reply; the key is forgotten
  ├─ gate: pending_approval ───────► "waiting for a decision"; the key is KEPT
  │                                  (what a repeat then does: Gated playbooks, below)
  ├─ gate: decided / refused ──────► the named answer; the key is forgotten
  └─ the wait ends (abort, or the backend's own 504)      ChatWaitEnded
        ▼
     read the claim — never send the chat again (that would be a dispatch)
       connector key:  GET  /api/agents/{agent}/connector/receipt?key=<key>
       email session:  POST /api/internal/mcp-auth/receipt
       → {state: none | in_flight | completed, execution_id}   idempotency_service.peek
        ▼
     {status: "queued_timeout", agent, run_id, execution_id, message}
       the message names get_result; no id yet → "call again with the same arguments"

the same call again, while the run is in flight
  │  same key → the backend answers 409 with the run's id (or the stored receipt)
  ▼
the same receipt; nothing is dispatched

the same call again, after the run finished with success
  │  same key → the backend answers the run's reply, X-Idempotent-Replay: true
  ▼
the reply, marked idempotent_replay: true; the key is forgotten, so the call
after this one is a new run

get_result(run_id, agent?)                 tools/connector.ts
  │  a malformed id answers run_not_found without a backend call
  ▼
connector key:  GET  /api/agents/{agent}/connector/result?run_id=
email session:  POST /api/internal/mcp-auth/result
  ├─ a result ──────────────► passed through; an ended run forgets its key,
  │                           so the next call is a new run
  ├─ 404 {code: run_not_found} ─► run_not_found
  ├─ a plain-string 404 / 403 ──► result_read_unavailable (no result read is
  │                               served on this instance)
  └─ a skill-gate answer ───────► the same named answer run_playbook gives
```

**The result read.** `get_result` proxies a result read that an edition may serve. Where
none is served the tool answers `result_read_unavailable`; the receipt, the retry key and
the two claim reads do not depend on it.

**The claim is the source of the run id.** The idempotency claim carries the execution id
from the moment the row exists (`attach_execution`), and `peek` reads it without taking a
claim. Scope is derived from authentication alone: `make_caller_scope` for a connector key
(`key:<key id>`), `make_inline_auth_scope` for a verified email. One caller's key reads
`none` in another's name.

**The email session's claim follows its run** (`routers/mcp_auth.py::inline_chat`):

| The run | The claim |
|---|---|
| answered | completed with the reply; a repeat replays it |
| the wait ended and the run is not known to be over (`execution_liveness`: live, may still report back, could not be read, or succeeded meanwhile) | completed with a receipt, never released: a release would let a repeat start that run again. A repeat is answered with the receipt while the run goes on, and with the run's reply once it has finished with success (below) |
| the wait ended and the run is over without an answer (`ended`, `gone`) | released; the plain `504` "try again" |
| failed, refused, or the row could not be created | released; a repeat runs |
| the request was interrupted | released in the `finally` (a cancel is not an `Exception`) |

A claim nothing will settle is taken back right after `begin`, by the rule `/chat` and
`/task` use, through the admission module's public entry point
(`dispatch_admission_service.reclaim_dead_claim`): a claim a dead process left in flight,
once its lease has passed and its run has ended or never existed (#3298), and a stored
receipt whose run ended without an answer (#3245). A run that is alive, may still report
back or succeeded keeps its claim. The door settles the decision that call returns, since
a reclaim takes the claim again under a new owner token.

**A stored receipt is read again on every repeat** (`mcp_auth_service.replay_answer`).
This door's wait ends long before a long run does, and the run never writes to the claim,
so the receipt alone would come back for the whole life of the claim; where no result read
is served, the reply could then not be read at all and the same request could not be run
again. So when the claim holds this door's own receipt and the run it names has finished
with success (`execution_liveness` says `succeeded` and the row agrees), the repeat is
answered with `{agent, response, execution_id}` built from the row
(`task_execution_service.result_from_execution_row`), the body a call that waited to the
end would have got, with `X-Idempotent-Replay: true`. The access gate has run first, the
run is the one the claim names (never an id the caller typed), and the claim is left as it
is. Any doubt answers the receipt: a run still going, a cancelled run's partial text, a
row that cannot be read. A stored reply is replayed as stored. The MCP server hands a
reply over and forgets the key, so the call after it starts a new run.

The row for this door is created in `mcp_auth_service.create_chat_execution`, before
dispatch. A door that creates its own row stamps whose turn it is itself (`execute_task`
stamps nothing on a row it was handed), so the helper takes every attribution column as a
keyword (today the verified email and the account its door matched,
abilityai/trinity-enterprise#1625) and offers the new row to
`execution_attribution.record_row`.

**Gated playbooks.** A request the skill gate holds answers `pending_approval`. Nothing
is sent to a connector key later, and the hint the MCP server appends for that case names
an operator tool (`list_recent_executions`), so the connector tool replaces that hint with
"call this tool again later with the same arguments"; the gate's own sentence stays. The
key is kept while the request waits, and the two callers then differ:

- **Connector key.** Its `/chat` hands the key to the gate as the request's occurrence, so
  the repeat reads the same request: still waiting, or its decision by name.
- **Email session.** Its door frees the claim when the gate stops the turn, and the gate
  there counts each call as its own request (the occurrence is the execution row, one per
  call). A repeat raises a new request, as it did before this change, up to the gate's
  per-requester cap. That caller is told the outcome in the Inbox and is not told to call
  again.

An approved request runs as a new execution. Its id is never given to the connector
caller, so `get_result` cannot read it.

**Stated limits.**

- **A repeat inside 24 h can be answered with the earlier run.** An occurrence that got a
  receipt stays open until its result is read to an end with `get_result`, a repeat is
  handed the answer, or 24 h pass. Until then the same call with the same arguments, from
  the same caller through the same MCP server process, starts nothing: it is answered with
  the earlier run's receipt, or with that run's reply once it has finished. Both carry
  `idempotent_replay: true`, on both sign-in paths. A playbook called every day with
  identical arguments meets this when yesterday's receipt was never followed up. To run it
  again: read the earlier run to its end with `get_result`, or call once more after the
  answer marked `idempotent_replay` (that answer ends the occurrence).
- A connector key's call on a pull-mode agent that outlasts the backend's own wait stores a
  receipt, and `/chat` replays a stored receipt for the life of the claim even after its
  run finished (#3245, unchanged here). That caller reads the outcome with `get_result`,
  where the instance serves it.
- The retry keys live in one MCP server process. A restart, or a second replica, does not
  have them: a repeat across either can start a second run.
- People who share one connector key are one caller: the same call from two of them is
  one run, and either can read its result.
- The receipt arrives after the playbook-list read, the `MCP_CHAT_TIMEOUT_MS` wait and at
  most `MCP_RECOVERY_TIMEOUT_MS` (5 s). A client whose own window is shorter than that sum
  gives up before the receipt. Raising `MCP_CHAT_TIMEOUT_MS` makes that worse.
- A result is readable for as long as the instance keeps the execution row
  (`execution_row_retention_days`).

**Tests.** `src/mcp-server/src/connector.test.ts` (the tool, through a fake client),
`connector-long-runs.test.ts` (the real `TrinityClient` over a stubbed `fetch`),
`inline-auth.test.ts`; `tests/unit/test_1412_connector_receipt.py` (the keyed read and the
fence), `tests/unit/test_848_mcp_inline_auth.py` (the email session's claim and row).

## Part D — what a connector key sends and is answered (trinity-enterprise#1681)

A connector key reaches its agent through `POST /api/agents/{agent}/chat`, the route every
caller uses. For this principal the route takes less and answers less. Requirements:
`docs/memory/requirements/mcp.md` §7.5.

```
POST /api/agents/{agent}/chat   (connector key)     routers/chat.py  chat_with_agent
  │  connector_service.is_connector_principal(current_user)
  │  request: message + caller_wait_ms            refused_chat_fields → 422
  │           any other field set                  connector_field_not_allowed
  ▼           (before the project check, the claim, the slot and the row)
the turn runs as a visitor's (#5227)
  ▼
answer:   a reply            → connector_service.chat_answer   ConnectorChatAnswer
          a replay           → the same function, over the stored snapshot
          a run still going  → status queued_timeout + the run id
          a failed turn      → connector_service.chat_error_detail: code + one sentence
```

**Turn tier (#5227):** the key is one shared secret, so the turn is nobody's.
`turn_tier_service.is_connector_key` (the principal's `connector_agent`, or scope `connector`;
not `is_connector_principal`, which also answers yes for a person signed in from an app) makes
`turn_origin_user_id` and `turn_origin_email` answer nobody, and `chat_signals.chat_trigger`
answers `mcp` with or without `X-Via-MCP`. The row therefore carries the key
(`source_mcp_key_id`, `source_mcp_key_name`), the trigger `mcp` and no person, and
`turn_actor` rates it `(share, visitor, None)`: the shell follows `visitor_shell`, standing
work is refused (`standing_work_refused`), and owner-only files stay closed. The same rule
reaches the skill gate (its trigger, its requester text and the held request), the agent's
prompt (the key's name, no `user:`), the queued capacity item, and the `chat_started` and
`idempotent_replay` audit rows (`mcp_client`, the key's id, no email). The turn runs with
`isolated_session`, so each `ask` starts a fresh conversation.
The result read of Part C decides by the key on the row and is unchanged. Rows written before
the upgrade keep the minting user.

**Where the turn is stored.** Its message and reply go to a `chat_sessions` row of their own,
status `connector` (`db/chat.py::CONNECTOR_RECORD`), one per agent and minting user, never to
that person's active session: the Chat tab, a voice call and `/chat/history` on a pull agent
build the person's next turn from their session, and a visitor's words must not get there.
`db/chat.py` leaves the record out of every read (the lists, one session by id, its messages,
the persistent history) unless the caller asks for it. `GET …/chat/sessions?status=connector`
lists the records and `GET …/chat/sessions/{id}?status=connector` opens one, for the minting
user and an admin; the agent's owner sees each run under Executions. Messages stored before
the upgrade stay in the minting user's session.

- **The answer is built from named fields**: `run_id`, `agent`, `status`, `response`, `started_at`, `completed_at`, `message`
  (`models.ConnectorChatAnswer`). Nothing is copied from the turn's answer by default, so a
  field that answer gains later stays out until it is named. The two times are read from the
  run's row; a row that cannot be read costs the times, never the reply.
- **A replay is shaped at the answer**, not at the store, so a snapshot of any age is
  answered the same way.
- **A failed turn** keeps the route's status and headers (`X-Trinity-Error-Code`,
  `X-Trinity-Execution-Id`, `Retry-After`). Its body is the code, one fixed sentence, and the
  retry hint when the turn gave one. A refused turn (`turn_refused`: the visitor switch is
  off on a runtime that cannot limit a turn) answers *This agent isn't taking conversations from connected apps right now. Please contact its owner.* instead (#5227);
  a person signed in from an app gets the same answer. A connector key on an OpenCode agent,
  which refuses every key's turn whatever the switch says (trinity-enterprise#1382), answers
  *This agent doesn't take conversations through a connector key. If it is yours, or you are
  an admin, connect with your own account instead of the key: sign in from this app, or use
  your own MCP API key.* Decided by `connector_service.key_refused_on_runtime` from the
  principal (a bound key, not a sign-in) and the agent's runtime the route already read, never
  from the refusal's text; on a replay too.
- **The request is an allow-list too** (`connector_service.CHAT_REQUEST_FIELDS`): the message
  and the wait the connector tools send with every call. `model`, `project_id` and `wake`
  are refused, and so is a field the request model gains later, until it is named.
  `X-Source-Agent` is refused for every principal that is not that agent
  (`resolve_source_agent`), and the calling-turn header is kept for an agent key only.
- **The tools hold the same fields.** `run_playbook` and `ask` pass a reply through
  `connectorAnswer` (`tools/connector.ts`), which builds the same named fields and adds
  `execution_id` beside `run_id`, as `get_result` does. Receipts, gate answers and the
  client's busy answer are not replies and are not touched.
- **The keyless door** answers its own named model (`McpInlineChatResponse`: `agent`,
  `response`, `execution_id`); the tool gives both doors one shape.
- **Every other principal** (a signed-in session, a personal key, an agent calling an
  agent) sends and receives what it did.

**Tests.** `tests/unit/test_ent1681_connector_chat_answer.py` (the route, driven with its
three service calls replaced: fresh, replayed, receipt, failed, refused fields, the other
principals), `src/mcp-server/src/connector.test.ts` (the tools).

## Part E — a person signed in to the MCP server (trinity-enterprise#1753)

One address, `/mcp`, for every agent the person can use. Rules: requirements `mcp.md` §7.9.

```
app → POST /mcp (Bearer <sign-in token>)        server.ts authenticate
  │  POST /api/mcp/validate                      whose token; the scope `oauth`
  ▼
list_playbooks / run_playbook / ask / get_result tools/connector.ts  resolveAgent
  │  agent named      → used as it is; the backend decides
  │  not named        → POST /api/mcp/validate?agents=1, read now, never remembered
  │                     none → said so · one → used · several → named, to choose from
  ▼
the four connector routes                        dependencies → mcp_sign_in_gate.enforce_routes
  │  connector off, not shared, no such agent → one 404 `sign_in_no_access`
  ▼
answer                                           signInRefusal(err, starts)
     each named refusal is one sentence. "Try again" is said only where nothing can have
     run; a run that may have started asks the person to check first.
```

The owner's side is `components/connector/ShareAddress.vue` on the connector panel, fed by
`ConnectorStatus.sign_in` and `external_access`.

Tests: `src/mcp-server/src/connector-sign-in.test.ts`,
`tests/unit/test_ent1753_sign_in_part_two.py`, `test_ent1753_agent_not_running.py`,
`test_ent1753_connector_off.py`, `src/frontend/tests/unit/connectorChannelPanel.mount.spec.js`,
`shareAddress.mount.spec.js`.
