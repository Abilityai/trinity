# Requirements — MCP Server & Agent Interop (A2A, Per-Agent Exposure)

> Part of Trinity's requirements set. Index & write-path rule: [requirements.md](../requirements.md).

---

## 7. MCP Server

### 7.1 Trinity MCP Server
- **Status**: ✅ Implemented
- **Description**: Agent orchestration via Model Context Protocol
- **Key Features**: FastMCP with Streamable HTTP, 62 tools, API key authentication
- **Flow**: `docs/memory/feature-flows/mcp-orchestration.md`

### 7.2 Per-User API Keys
- **Status**: ✅ Implemented
- **Description**: Generate, revoke, and track usage per key

### 7.3 MCP Execution Query Tools (MCP-007)
- **Status**: ✅ Implemented (2026-03-25)
- **Requirement ID**: MCP-007
- **GitHub Issue**: #19
- **Description**: MCP tools for querying execution history, polling async results, and monitoring agent activity
- **Key Features**: `list_recent_executions`, `get_execution_result`, `get_agent_activity_summary`; enables async polling pattern for agent-to-agent collaboration beyond 60s MCP timeout
- **`search_executions`** (abilityai/trinity-enterprise#653, 2026-09-19): grep over the execution corpus (prompt/response/error) with bounded excerpts — `mode=substring` (default) or `mode=regex` (POSIX, PostgreSQL only; matched and excerpted by the database, never by Python `re`) — proxying the entitlement-gated enterprise execution-search route. Available to the system agent and user-scoped keys only — agent-scoped keys are refused at the backend and never see the tool (per-tool `canAccess` allow-list). Absent/unentitled module → `available:false`, never an empty result.
- **Spec**: `docs/requirements/MCP_EXECUTION_QUERY_TOOLS.md`

### 7.4 Configurable MCP Server URL (MCP-URL-001)
- **Status**: ✅ Implemented (2026-03-25)
- **Requirement ID**: MCP-URL-001
- **GitHub Issue**: #76
- **Description**: Admin-configurable MCP server URL displayed on the API Keys page connection snippets. Replaces hardcoded `http://{hostname}:8080/mcp` which is wrong for production deployments where MCP is proxied through nginx.
- **Key Features**: `GET/PUT/DELETE /api/settings/mcp-url` endpoints, URL validation (requires `http(s)://` and `/mcp` suffix), Settings UI section with save/reset, auto-detect fallback when not configured
- **Flow**: `docs/memory/feature-flows/platform-settings.md`

### 7.5 Per-Agent MCP Connector (ent#46; OSS-core since #118)
- **Status**: ✅ Implemented — OSS-core (relocated from the enterprise submodule by #118; originally ent#46/#55/#51)
- **GitHub Issue**: trinity-enterprise#118 (OSS-core move); ent#46 / ent#55 (original)
- **Description**: Expose a single agent as a per-agent MCP connector — an end user adds it to their AI client (Claude Code, Cursor, Claude Desktop) in one line, turning the agent's `user_invocable` playbooks into MCP tools. The agent holds all credentials server-side; only a scoped, revocable key reaches the client. Available in **every edition** (no `mcp_connector` entitlement).
- **Key Features**:
  - Owner CRUD under `/api/agents/{name}/connector*`: `GET`/`PUT` config (enable toggle + exposed-playbook allow-list), `POST /connector/key` (mint/regenerate — secret returned once, auto-enables), `DELETE /connector/key` (revoke). `GET /connector/playbooks` is connector-key-readable.
  - Scoped key = a row in the OSS `mcp_api_keys` table with `scope='connector'`, bound to the agent; validated by the existing OSS auth fence (`dependencies._enforce_connector_scope`) which fences a connector key to an exact route allowlist on its bound agent: `POST /{agent}/chat`, `GET /{agent}/connector/playbooks` and the two reads below (trinity-enterprise#1412).
  - Per-client copy-paste setup snippets (`services/connector_service.build_snippets`): Claude Code CLI + `.mcp.json`, Cursor, Claude Desktop.
  - Exposed-playbook allow-list (ent#55): `enterprise_connectors.exposed_playbooks` JSON array (NULL ⇒ all `user_invocable`); `user_invocable:false` playbooks are **never** exposed even if listed; `automation:gated` passed through as advisory metadata.
  - MCP proxy tools (`src/mcp-server/src/tools/connector.ts`, already OSS): `list_playbooks`, `run_playbook`, `ask`, `get_result` — visible only to `scope='connector'` sessions.
  - **A run longer than the tool-call window answers a receipt, not an error (trinity-enterprise#1412).** The MCP server waits `MCP_CHAT_TIMEOUT_MS` (25 s) for `run_playbook` / `ask`. When that wait ends it reads which run its own request started and answers `{status: "queued_timeout", agent, run_id, execution_id, message}`; `run_id` and `execution_id` are the same value. The message names `get_result`, never an operator tool. Both sign-in paths (connector key, §7.6 email session) answer it.
    - *One run per call.* Every connector dispatch carries an `Idempotency-Key` (Invariant #18). The MCP server keeps one random key per call, in memory, until that call's answer has been handed over: a repeat of the same call while its run is in flight answers the same receipt and starts nothing; a repeat after the answer was handed over is a new run. A gated playbook's request is one occurrence for the same span on the connector-key path, whose `/chat` hands the key to the skill gate: a repeat while it waits answers "still waiting" and one after the decision is a new request. On the §7.6 email path each call is its own request to the gate, as before. Stated limits: the keys live in one MCP server process (a restart, or a second replica, forgets them, so a retry across either can start a second run); people who share one connector key are one caller.
    - *The run id is read, never re-sent.* `GET /api/agents/{name}/connector/receipt?key=` (connector key) and `POST /api/internal/mcp-auth/receipt` (§7.6) answer `{state: none | in_flight | completed, execution_id}` from the caller's own idempotency claim (`idempotency_service.peek`). A read cannot start a dispatch.
    - *`get_result(run_id, agent?)`* is the fourth connector tool, visible exactly where the other three are. It proxies a result read that an edition may serve; where none is served it answers `result_read_unavailable`. The tool passes a served answer through, answers `run_not_found` for the read's coded 404 and for a malformed id (without a backend call), keeps a skill-gate answer's name, and forgets the call's retry key once the read says the run has ended.
    - *Operator note.* The receipt arrives after the playbook-list read, the `MCP_CHAT_TIMEOUT_MS` wait and at most `MCP_RECOVERY_TIMEOUT_MS` (5 s). A client whose own tool-call window is shorter than that sum gives up before the receipt; raising `MCP_CHAT_TIMEOUT_MS` makes it worse, not better.
    - *Fence.* The connector key's route allowlist is exactly four pairs: `POST /{agent}/chat`, `GET /{agent}/connector/playbooks`, `GET /{agent}/connector/receipt`, `GET /{agent}/connector/result`.
  - **What a connector key sends and is answered on the chat route (trinity-enterprise#1681).** On `POST /{agent}/chat` a connector key sends `message` and `caller_wait_ms` (the wait the connector tools send with every call); any other request field is refused with 422 `connector_field_not_allowed`, before any claim or row. It is answered the reply and the run's identity: `run_id`, `agent`, `status`, `response`, `started_at`, `completed_at`, `message` (`models.ConnectorChatAnswer`), on a fresh answer and on a replay. A run still going answers `status: queued_timeout` with the run id; a failed turn answers its code and one fixed sentence. Request and answer are allow-lists over named fields: a field either gains later is refused, or left out, until it is named. `run_playbook` and `ask` hand the client the same fields (`connectorAnswer`). Every other principal sends and receives what it did.
  - **A connector key's turn is a visitor's (#5227).** `turn_tier_service.is_connector_key` makes `turn_origin_user_id` / `turn_origin_email` answer nobody and fixes the trigger to `mcp` (`chat_signals.chat_trigger(connector_key=True)`, with or without `X-Via-MCP`), so the row carries the key (`source_mcp_key_id`, `source_mcp_key_name`) and no person; `_rate` answers `share / visitor`. The shell follows `visitor_shell`, standing work is refused, the agent's prompt and the skill gate's requester text name the key and no user, the gate's held request and the queued capacity item name nobody, and the `chat_started` and `idempotent_replay` audit rows name the key (`mcp_client`, the key's id) with no email. Each turn runs with `isolated_session`, so it starts a fresh conversation. A refused turn (`turn_refused`: on Gemini CLI or Codex while the visitor switch is off; on OpenCode always, since it refuses every visitor whatever the switch says, trinity-enterprise#1382) answers the key, and a person signed in from an app, *"This agent isn't taking conversations from connected apps right now. Please contact its owner."* in place of the failure sentence (`connector_service.chat_error_detail`). A person signed in from an app (§ sign-in) uses the same routes but is not a connector key: their turn stays their own. The result read (§ above) is decided by the key on the row and is unaffected. Stated limits: rows and chat messages written before the upgrade keep the minting user. The turn's message and reply are kept in a chat session of their own (status `connector`), which no person's chat, voice call or history reads; `status=connector` on the two chat session routes lists and opens it for the minting user and an admin.
  - UI: `ConnectorChannelPanel.vue` + `ExposedToolsPanel.vue` in **Settings › Integrations**, shown to all agent owners (un-gated).
- **Schema**: `enterprise_connectors` (name kept for zero-migration adoption of existing enterprise installs) — dual-track (SQLite `db/migrations.py:enterprise_connectors_table` + Alembic `0015_enterprise_connectors`).
- **Part B (email-auth onboarding)**: see §7.6 — inline `request_login`/`verify_login` so an external user on the agent's sharing allow-list connects with just their email (no pre-minted key).
- **Flow**: `docs/memory/feature-flows/mcp-connector.md`

---

## 7.6 MCP Inline Email Auth (#848)

- **Status**: 🚧 In Progress. Deprecated where sign-in at the MCP address (§7.9) is offered: that address answers a call without a credential with the browser sign-in, so this one does not open there. It stays for instances without it.
- **GitHub Issue**: #848 (public) — Part B of trinity-enterprise#118
- **Description**: Let an external user authenticate to Trinity **from inside their MCP
  client** using the existing 6-digit email-code flow, with no pre-minted API key and no
  web-UI visit. They install a keyless connector config, call `request_login(email)`,
  receive a code, call `verify_login(code)`, and can then use the exposed playbooks of
  every agent shared with that email. Mirrors Telegram's inline `/login` (§Channels), the
  established Trinity pattern for binding a verified email to a channel identity.

### Credential model — session, not a minted key

Per the #848 design sign-off, inline login credentials the **session**; it never returns a
`trinity_mcp_*` key to the client. This matches every other channel (Telegram/Slack/WhatsApp
bind a verified email server-side and hand the user nothing).

Consequence to design around: **FastMCP sessions are per-connection**, so an inline login
lasts only as long as the MCP client's connection — a client restart requires logging in
again. Accepted as the cost of the no-credential-on-disk model.

### The session id is the credential (#2035) — deploy over TLS only

"Session, not a minted key" has a consequence the original design did not state: what
identifies the session is the `Mcp-Session-Id` header, and the client resends it on every
request. MCP streamable HTTP is discrete POSTs, so the mcp-server re-authenticates each one
and — for the keyless tier, which has no credential to re-present — resolves the verified
identity from a store keyed by that header (`createAnonymousSessionStore`, `server.ts`).
**For this tier the header therefore IS a bearer credential.** Shipping #848 without that
memo is what made keyless sign-in non-functional (#2035): `verify_login` succeeded and the
next call answered `login_required`.

Operator consequences, in the order they bite:

- **Expose the MCP port over TLS only when `MCP_INLINE_AUTH_ENABLED` is on.** A plain
  header over plain HTTP is sniffable, and whoever reads it holds the signed-in session
  until it expires. Keyed connector clients are no worse off — their key is on the wire
  either way — but the keyless tier turns a routing detail into a secret.
- **It is not written to logs in full.** Trinity's own code logs an independent correlation
  id instead, and the bundled `mcp-proxy` prints the raw id on three paths, so the
  mcp-server truncates it at the console boundary (`log-redaction.ts`). Without that, Vector
  would ship every live keyless session id to `/data/logs` in plaintext.
- **Expiry is the only exit: 30 min idle, 4 h absolute.** There is no `logout` tool, and no
  usable disconnect signal to evict on — the MCP SDK's `close()` only aborts the SSE stream,
  and the DELETE that would end the server-side session is sent solely by the opt-in
  `terminateSession()`, so a client that simply quits leaves the entry to age out.
  Restarting the mcp-server drops every keyless session at once.
- **Clearing the conversation in an MCP client does not log out.** `/clear` in Claude Code
  resets the model's context, not the transport session; the connection — and the signed-in
  identity on it — survives.

What bounds the damage: the backend re-gates **authorization** on every call
(`email_has_agent_access` + connector-enabled), so a stolen session confers the asserted
identity with live permissions, not frozen ones — unshare the agent and the next call 403s.
Only authentication is remembered. Memoization is scoped to the anonymous tier and is
unreachable from the keyed path, which is pinned by a source guard
(`src/inline-auth-scope.test.ts`) rather than by comment: memoizing a keyed session would
let `Mcp-Session-Id` alone stand in for a key that was never presented.

### Anonymous session tier

- `MCP_INLINE_AUTH_ENABLED` (env, **default OFF**) gates the whole feature. With it off,
  behaviour is byte-identical to today: a request with no `Authorization` header is
  rejected at `authenticate` and no session is created.
- **TWO processes read this one key**, so it must be wired into **both** the `backend` and
  `mcp-server` services in **both** `docker-compose.yml` and `docker-compose.prod.yml` —
  four wirings. The mcp-server read (`server.ts`) is the session-tier gate; the backend read
  (`config.py`) gates `/api/internal/mcp-auth/*` (404 when off) and the keyless connector
  snippet. Neither compose file carried it when the feature was first written, which fails
  *safe* but renders the whole feature un-switchable: the surface 404s, keyless connections
  are refused and `keyless_snippets` never appears, with no operator lever. Neither CI nor
  `/verify-local` can catch that class — both boot at defaults, so a flag that can never be
  turned on boots clean and goes green. `GET /api/settings/feature-flags` surfaces
  `mcp_inline_auth_enabled` (observability-only) so an operator can confirm the two halves
  agree after a deploy.
- **Operational prerequisite:** set `INTERNAL_API_SECRET` **explicitly** in production
  rather than relying on its `→ SECRET_KEY` fallback. This feature widens that secret — a
  holder can assert any verified email over the internal surface. It grants no privilege
  beyond internal-secret compromise (already backend god-mode over `/api/internal/*`), but
  the value now deserves its own rotation lifecycle rather than `SECRET_KEY`'s. (CSO N1.)
- **A keyless caller's turn is rated as their account (abilityai/trinity-enterprise#1625):** the chat
  route records the verified address's account on the turn (`source_matched_user_id`), so
  the agent's owner or an admin gets the full owner tier and a shared person is a shared
  person: no shell, refused on Gemini/Codex/OpenCode agents, no standing work. Before, every
  keyless turn was a visitor and held the shell while the agent's visitor switch was on.
  Every keyless caller has an account (sign-in creates one) and the per-call gate requires
  access, so every keyless caller is matched: script-running playbooks that relied on the
  visitor shell stop working for shared callers. The match adds nothing for a holder of the
  internal secret, who could already set any trigger. OAuth sign-in is not part of this.
- With it on, a request carrying **no** `Authorization` header yields a truthy
  **anonymous sentinel** auth context (`scope: "anonymous"`), not `undefined`. A request
  carrying an **invalid** key still throws — a wrong credential is an error, an absent one
  is an invitation to log in.
- The sentinel must be truthy and must not carry an `authenticated: false` key: fastmcp
  skips `canAccess` filtering entirely for a falsy auth (`#createSession`, giving a session
  EVERY registered tool) and rejects `{authenticated: false}` outright. Verified against
  `fastmcp@4.12.1`, the version `package-lock.json` resolves; the behavioural test
  `tool-visibility.test.ts` pins it so a future bump cannot quietly change it.
- Tool visibility is enforced by the §7.5 allow-list gates (`operatorOnly` /
  `connectorOnly` / anonymous), hardened for this feature — operator tools are never
  visible to an anonymous or unknown scope.

### Static tool surface (no reconnect)

The anonymous session is advertised the **same** tool set before and after login —
`request_login`, `verify_login`, and the connector tools. Login flips tool *behaviour*, not
tool *visibility*: before verification the connector tools return a "log in first" error.
This is deliberate, but NOT because the list cannot change. FastMCP *does* re-filter a
live session against its current auth (`FastMCPSession.toolsListChanged`), and Trinity
triggers exactly that every ~20s through the #846 exposed-agents reconciler. That makes a
login-state-dependent gate **non-deterministic**: visibility would flip whenever the
reconciler happened to fire, unrelated to the login itself. A static surface is
predictable. (A second hazard points the same way: `updateAuth` *replaces* the session's
auth object rather than mutating it, which would silently discard the in-place upgrade.)

### Keyless setup surface

The owner shares the agent **without minting a key**: the connector panel shows a
"Share without a key — sign in by email" block whenever `ConnectorStatus.inline_auth_available`
is true (i.e. `MCP_INLINE_AUTH_ENABLED` is on), carrying `keyless_snippets` — the same
per-client config blocks as the keyed setup but with no `Authorization` header, so the
client connects as an anonymous session and signs in via `request_login`/`verify_login`.
`services/connector_service.build_keyless_snippets` and `build_snippets` share one
`_client_snippets` builder so the keyed and keyless variants cannot drift. The keyless
config is offered **only** when the flag is on — an anonymous MCP session is rejected
otherwise, so the config would not connect (no dead setup instructions).

### Backend access path

An email-verified session holds no API key, so the MCP server reaches Trinity over a
dedicated **internal** surface authenticated with `X-Internal-Secret` and carrying the
verified email. The backend gates every such call on `db.email_has_agent_access(agent, email)`
(the same primitive the channel access gate uses, #311) — the internal secret authenticates
the *caller*, never the *authorization*. Alternatives rejected: minting a session-scoped key
cannot be revoked on disconnect (FastMCP's session `#auth` is private, so a `disconnect`
event cannot be correlated back to the minted credential) and would leak rows into
`mcp_api_keys` indefinitely.

**The chat call is a full trigger boundary (trinity-enterprise#1412).** `POST
/api/internal/mcp-auth/chat` creates its execution row before dispatch and records it on
the idempotency claim at once, so the claim names its run while the run is in flight
(the in-flight `409` carries `execution_id`). A wait that ends while the run is not known to be over (still live, may still
report back, unreadable, or succeeded meanwhile) completes the claim with a receipt instead
of releasing it; a failed, cancelled, refused or interrupted run releases it. A claim nothing
will settle is taken back right after `begin`, by the rule `/chat` and `/task` use
(`dispatch_admission_service.reclaim_dead_claim`): one a dead process left in flight, once
its lease has passed and its run has ended or never existed, and a stored receipt whose run
ended without an answer. A run that is alive, may still report back or succeeded keeps its
claim. A repeat that finds a stored receipt is answered with the receipt while the run goes
on, and with the run's reply (`{agent, response, execution_id}`, marked as a replay) once
the run has finished with success: this door's wait ends before a long run does, and
without that rule the reply could not be read where no result read is served.
`POST /api/internal/mcp-auth/receipt` reads the claim (§7.5). Both re-gate on the verified
email's own access before anything else, like every call on this surface: the internal
secret learns nothing about a run that email did not start.

### Whitelist and access gate

Inline login **bypasses the email whitelist**, matching Telegram's inline `/login`. This is
required for the feature to serve its purpose: `POST /api/auth/email/request` silently no-ops
for a non-whitelisted email, so a whitelist-gated flow could never onboard the external users
this exists for. First login creates a `user`-role account per #314 (chat-only grant, no
silent promotion).

Authorization is `db.email_has_agent_access` (the same primitive the channel gate uses),
re-checked on **every** data call. A denial is a **flat, uniform 403** — it does NOT write an
`access_requests` row, deliberately diverging from the channel gate:

- The channel gate runs **once per inbound conversation**, so an access request there is a
  bounded, user-initiated act. The inline gate runs **per tool call**, where the same write
  would let any caller spam `access_requests` rows for arbitrary agent names.
- There is also no natural trigger: inline login has no per-agent request step, and `verify`
  returning an empty `agents` list is already the normal "nothing shared with you yet"
  outcome.

`no-access`, `connector-disabled` and `no-such-agent` all return the **same** 403 body —
splitting them would enumerate the fleet (Invariant #8, self-uniform handlers).

**Deferred:** a deliberate "request access to agent X" affordance (an explicit tool, rate-limited
per session, writing one `access_requests` row) is the right home for the #311 request path and
is out of scope here.

**Known-address gate.** `request_login` is reachable unauthenticated, so it must not become an
open email relay: a code is generated only for an address Trinity already knows (a `users` row,
or an `agent_sharing` entry). This lookup **fails closed** — an inability to answer "do we know
this address" must not degrade into "email anyone who asks". It is a send-worthiness test only,
never authorization.

**Email-login switch.** Inline login obeys the administrator's email-login switch
(`email_auth_enabled`, else `EMAIL_AUTH_ENABLED`), read as the web login reads it. Switched off,
`request_login` sends no code and stores none, with the same constant answer, and `verify_login`
refuses every code with the usual 401 before redeeming it, so the code is not spent and no account
is created. That refusal is handled as a wrong code is, so the two cannot be told apart: it counts
against the address's failed-attempt and code-attempt limits and writes a `login_failed` audit row.
An administrator who switched email login off therefore still sees failed logins from this door
in the audit log. A setting that cannot be read counts as off. A session already signed in is not ended:
it ends with its connection or its expiry, and each call still re-checks the agent's access. The
switch governs the platform's sign-in only: Telegram's `/login`, which this login mirrors, binds an
address to a chat sender and makes no account, and does not read it.

Because the whitelist is bypassed, the OTP primitives (`db.create_login_code` /
`db.verify_login_code`) are used directly rather than the whitelist-gated
`/api/auth/email/*` endpoints. **Telegram's path has no rate limiting** — acceptable behind
Telegram's bot API, not on an open MCP port — so inline auth additionally applies the
existing `check_login_rate_limit` / `check_otp_rate_limit` limiters.

### Enumeration safety

`request_login` returns a **generic, branch-independent** response whether or not the email
is known (mirrors `auth.py`'s generic response, #186) and emits **no** audit event — any
per-branch signal (message, timing, audit row) is an enumeration oracle. `verify_login`
outcomes ARE audit-logged (`AuditEventType.AUTHENTICATION`, `login_success`/`login_failed`,
`source="mcp"`), matching the web email path.

- **Flow**: `docs/memory/feature-flows/mcp-connector.md`

### 7.7 System apply over MCP (trinity-enterprise#695)

- **Status**: ✅ Implemented (MCP tool). The backend route it proxies, `POST /api/systems/apply` (requirements: `roadmap.md` §16.5, apply mode), ships on its own; until it is on the build the tool answers `not_available`.
- **GitHub Issue**: trinity-enterprise#695
- **Description**: `apply_system({manifest, dry_run?})` reconciles a live instance to a system manifest over MCP: it posts `{manifest, dry_run}` to `POST /api/systems/apply` and returns the plan or the apply report. It is a NEW tool, not a `mode` argument on `deploy_system`: a caller (a controller agent) drives several instances that can run different builds, and a released `deploy_system` has no `mode` in its schema, so `mode: "apply"` sent to an older instance would be dropped and run CREATE, suffixing the fleet. An unknown tool name fails closed. `deploy_system`'s request and its 2xx results are unchanged (create mode stays byte-identical, AC6); since #4027 its non-2xx answers, the 500 `failed` report above all, come back as a returned result instead of a thrown error.
- **Rules**:
  - **`dry_run` defaults to `true`** (`dry_run ?? true`), the opposite of `deploy_system`: an unwanted preview costs a round trip, an unwanted apply writes to existing agents. Only an explicit `dry_run: false` applies.
  - **Never throws.** Client resolution happens inside the same `try` as the request, so a missing API key comes back as `{success: false, error}`, not as an opaque transport failure. A real run (`dry_run: false`) whose request went out but got no answer adds a `note` that some writes may already have been applied and that a dry run shows where the system stands (apply is idempotent); a missing key or a dry run never carries it.
  - **Thin mapping**, so a status-code change in the backend contract cannot silently break the tool: a 2xx body is returned verbatim; **404 and 405** (a build without the route) → `{success: false, not_available: true, http_status, error, detail}`, whose message says not to fall back to `deploy_system` (create-only: it would add `_2` copies of members that exist); **403** → `{success: false, not_permitted: true, http_status: 403, error, detail}` with the hint "apply is human-only: run it with a person's credential"; **any other non-2xx with a JSON object body** (the 409 / 503 / 500 apply reports, a 400, 401 or 422) → that body AS the result, with `http_status` and `success: false` added, so `status`, `blockers[]` and `failed[]` reach the caller intact; **anything else** (a JSON scalar, array or null, or a non-JSON body) → `{success: false, http_status, detail}` with the raw value as `detail`.
  - **Audit honesty.** A 403 is serialised through `access.ts::accessDenied`, so its tool-call audit row says `denied: true` (#2807). No other refusal (409 blockers, 503 retryables, 500, 400, 401, 422, 404/405) is an authorization denial, so none is stamped as one: each is returned as a result and stamped through `audit.ts::toolFailed` (`ToolOutcome` kind `failed`), so its row says `success: false` with no `denied` key and a short reason (`HTTP <s>`, plus the report's `status` or the backend's own string detail where one exists; the per-status reasons are in `system-manifest.md`), the caller's bytes unchanged (#4026). A missing key and a lost connection are stamped the same way, with the client error as the reason.
  - **Access policy row** `none` (`access.ts`): the tool takes a manifest, not an agent; the backend enforces the per-member manage checks and refuses every non-person key.
  - **Shown to person sessions only.** Its own `canAccess` allow-lists the `user` scope, what the backend's `require_person` admits over MCP, so an agent, connector or system session neither lists it nor can call it by name (the #3435 shape; a null or unknown scope fails closed).
  - **Forwards to the configured backend with the caller's key**: with API-key auth on, each call builds a client on the server's configured backend URL carrying the calling session's own key, whatever that origin is.
- **Tests**: `src/mcp-server/src/tools/systems.apply.test.ts`, always through the registered, audit-wrapped tool: over the real MCP transport; a session with no API key (which that transport's authentication refuses before any tool runs) in-process through FastMCP's own session; and the other-hostname case in-process too, by choice, so an https DNS origin needs no network (`fetch` stubbed).
- **Flow**: `docs/memory/feature-flows/system-manifest.md`

#### 7.7.1 `naming:` on the systems tools (trinity-enterprise#1030)

- **Status**: ✅ Implemented (text + one optional parameter, no new tool).
- **Rules**: `get_system_manifest({system_name, naming?})` forwards `naming` (`prefixed` | `bare`, a zod enum, so any other value is refused before a request) as the export route's `?naming=` override and sends no query when it is omitted (the backend infers). Its `system_name` text says membership is by the system tag with a `'{system_name}-*'` fallback, replacing the stale "All agents matching" line (#2373). `deploy_system` and `apply_system` name `naming: bare` in their manifest text; `apply_system` says an untagged declared agent is adopted under it (`adopted[]`). Every systems tool description stays under the 2,048-character cut (#3234).
- **Tests**: `src/mcp-server/src/tools/systems.naming.test.ts`.

#### 7.7.2 The target-state keys on the systems tools (trinity-enterprise#1030)

- **Status**: ✅ Implemented (text only, no new tool or parameter).
- **Rules**: `deploy_system`'s manifest text shows `skills` / `skill_sets`, `gates`, `grants` (written only for an admin in a signed-in session), `seat` / `person_seats` (no person; `holder: member` + `kind: primary` seats the instance's recorded member — trinity-enterprise#1174, stated in `apply_system`'s manifest parameter text, not its description) and `deploy: false`. `apply_system`'s description says these keys are additive — an absent key or a held extra is reported, never revoked — that grants need a signed-in admin, and that `summary` counts write | report | unobserved per group; its manifest text lists the keys, says a person seat never carries a person or an email, and names the `declared_only` verdict. Every systems tool description stays under the 2,048-character cut (#3234; `apply_system` is at 2,033).
- **Tests**: `src/mcp-server/src/tools/systems.naming.test.ts`.

### 7.8 External MCP access (trinity-enterprise#1101)

- **Status**: ✅ Implemented.
- **GitHub Issue**: abilityai/trinity-enterprise#1101
- **Description**: A fresh install does not serve `/mcp` to clients outside the server until an admin turns it on. One instance-wide switch, **Settings → MCP Keys → External MCP access**. Agents on the instance are never affected.
- **Rules**:
  - **The setting.** `system_settings['mcp_external_access']` (`"true"` / `"false"`). Resolver `settings_service.is_mcp_external_access_enabled() → (enabled, source)`: the Settings row wins in BOTH directions (`source="settings"`), else `MCP_EXTERNAL_ACCESS` in `true`/`1`/`yes` turns it on as an opt-in (`"environment"`), else **off** (`"default"`). A settings-read error falls to env/default. The backend is the **sole** resolver; the MCP server never reads the env key.
  - **One write path.** `PUT /api/settings/mcp-external-access` (`{"enabled": bool}`, `StrictBool`; `assert_admin`, so agent keys are refused) and `DELETE` (clears the row so env/default decide); both audit-logged as a `CONFIGURATION` / `settings_change` event, the DELETE only when a row was removed. `GET` is any authenticated user (the MCP Keys page is not admin-only) → `{enabled, source, env_value, advertised_url, raw_port_bind_address}`. The generic `PUT /api/settings/{key}` refuses the key with 422. `GET /api/settings/feature-flags` carries `mcp_external_access_enabled` (observability only). `ConnectorStatus.external_access {enabled, source}` lets the exposed-agent panel hold **Copy connection config** while off.
  - **The migration rule (fresh vs upgraded).** Data-only, insert-only, dual-track: SQLite `mcp_external_access_backfill` + Alembic `0118_mcp_external_access_backfill` (after `0117`), both calling `db/migrations.py::run_mcp_external_access_backfill`. No row AND at least one `users` row → write `'true'`; anything else → nothing. A fresh DB has no users when migrations run (the admin is provisioned after `init_database`), so the default (off) applies; an upgraded install keeps external access on. An existing row, either value, is never touched. `downgrade()` is a no-op (removing the row would disconnect every off-box client). The users-row check is only the fresh-vs-upgraded signal; the switch itself is a system setting.
  - **The gate.** In the MCP server, `session-front.ts::front()`, before authentication and before the #4060 session layer. Peer rule (`external-access.ts::classifyPeer`, socket address): loopback, or `172.28.0.0/16` (the agent network) except its gateway `172.28.0.1`, is **on-box**; everything else — the ingress `/24` (nginx, cloudflared), every bridge gateway (a host-forwarded raw-port caller, Docker Desktop, a host proxy such as Caddy on loopback), `172.29/16`, public addresses, IPv6 — is **off-box**. **An HTTP request that came through Cloudflare is off-box whatever address it arrives from:** an on-box peer whose request carries `CF-Connecting-IP`, `Cf-Ray` or `CDN-Loop` (`external-access.ts::edgeHeader`; any one is enough, by presence alone, and no value is read) is treated as off-box in `front()`. The rule can only restrict: no header turns an off-box peer into an on-box one. Such a request logs one warning per distinct inside address, for the first 8 addresses after a start; the line names the header, never its value. The listener takes no header-count limit, so that the rule does not depend on the Node version: past the default count of 1,000 header lines, Node 22.23.0 and 24.16.0 drop the extra lines and serve the request, which would hide the header, while Node 22.24 and 24.19 answer 431 (Node's 16 KiB header size limit stays). Not recognised: a forwarder that adds none of these headers (`architecture/security.md` §2a lists them). Off-box, the gate is an **allowlist on the parsed path** (`session-front.ts::offBoxAlwaysOpen`, `new URL(req.url, …).pathname` — the parse mcp-proxy routes on): only `GET`/`HEAD /health` and `DELETE /mcp` pass without an `on` verdict; every other path, spelling (`/x/../mcp`, `/%2e/mcp`, absolute-form), method and transport — including mcp-proxy's legacy `/sse` + `/messages`, which fastmcp exposes no option to disable — is refused. IPv6-enabled Docker daemons are unsupported for the gate (their peers read off-box). The verdict comes from `GET /api/internal/mcp-external-access` (`X-Internal-Secret`), pre-fetched with bounded retry before the transport starts, cached 10 s, kept through a backend error (stale-while-error). The listener is captured unconditionally; a failed capture refuses to start rather than serve an ungated listener. `front()` strips any incoming `x-trinity-peer-class` and sets its own (no consumer yet).
  - **The refusals.** Off → `403`, `X-Trinity-Refusal: external_mcp_access_off`, JSON-RPC `{"code": -32003, "message": "external_mcp_access_off: … Settings → MCP Keys → External MCP access."}`. No verdict obtainable (backend not answered yet, or `INTERNAL_API_SECRET` empty) → `503`, `X-Trinity-Refusal: external_mcp_access_unverified`, `Retry-After: 5`, same code, message naming the reason. Never 404 (distinct from #4060's `-32001 Session not found`).
  - **Tunnel bypass closed.** In prod/hosted compose the MCP server holds the reserved ingress address `${TRINITY_PROXY_PREFIX:-172.30.0}.5` and cloudflared's `extra_hosts` pin `mcp-server` / `trinity-mcp-server` to it, so a tunnel rule aimed straight at the container arrives off-box. A route that misses the pin (another name, the container's agent-network address, an operator's own `cloudflared` attached to the agent network) arrives from an on-box address and is off-box by the header rule above, so a wrong service name on an HTTP route is refused while the switch is off, not served. A raw TCP route through a tunnel carries no such headers and is not covered. The only off-box doors are nginx `/mcp` and the raw port, and every path on them is behind the switch.
  - **The bind key.** `MCP_BIND_ADDRESS` is the interface the raw `:8080` is published on, in all three compose files (`${MCP_BIND_ADDRESS:+${MCP_BIND_ADDRESS}:}8080:8080`). `.env.example` and `start.sh::provision_site` ship `127.0.0.1`; an upgraded `.env` without the key keeps every interface; a `--hosted` upgrade never moves it. It is also wired into the backend so the advertised URL is honest: a request carrying `X-Forwarded-Proto` → `<origin>/mcp` whatever the scheme; otherwise the bind set → `http://127.0.0.1:8080/mcp`, unset → `http://<host>:8080/mcp`. `MCP_EXTERNAL_ACCESS` is wired into the backend in all three compose files and documented commented-out in `.env.example`.
  - **UI.** Settings → MCP Keys: a `BaseToggle` (admin) or read-only status line, the source line, **Clear** when a Settings value is saved, and an off-state callout in place of the connection snippet; the snippet URL is the server's `advertised_url`. Every fresh install, local dev included, flips the toggle once before an off-box client connects.
- **Tests**: `tests/unit/test_ent1101_external_mcp_access.py`, `tests/unit/test_ent1101_migration.py`, `tests/unit/test_ent1101_mcp_bind_address.py`, `src/mcp-server/src/external-access.test.ts`, `src/mcp-server/src/session-front.test.ts`, `src/frontend/tests/unit/mcpKeysExternalAccess.mount.spec.js`, `src/frontend/tests/unit/mcpExposedPanelExternalAccess.spec.js`.
- **Flow**: `docs/memory/feature-flows/platform-settings.md`

### 7.9 Signing in to the MCP server as a person (trinity-enterprise#1752)

- **Status**: 🚧 Offered where a sign-in provider is registered and external MCP access is on; without a provider every address below answers as before. Parts: trinity-enterprise#1752 (the mechanism), trinity-enterprise#1753 (the tools and the pages around it). Parent: abilityai/trinity#1210.
- **Description**: an app (Claude, an editor) connects to the one `/mcp` address without a pasted key. A refused call tells the app where to sign in; the person signs in there and allows the app; the app then calls with a token of that sign-in. The core owns what such a token is worth. Who may sign in, the pages and the tokens belong to the registered provider.
- **Rules**:
  - **The slot.** `services/mcp_sign_in_gate.py`: `offer()` (the addresses where sign-in is offered), `resolve(token)` (whose token it is, or nothing; a fault raises), `end_for_user(user_id)`, and optionally `count_for_user(user_id)`. No provider: a sign-in token is an unknown bearer.
  - **The scope.** A signed-in caller is the person's account with `mcp_scope = "oauth"`. The value is in no allowlist (`ADMIN_GATE_SCOPES`, `PERSON_SCOPES`, `OPERATOR_SCOPES`), so a new route or tool refuses it until someone decides otherwise. Its one permission, `agents:use`, opens the four routes behind the connector tools, on an agent whose connector is on.
  - **The tools (trinity-enterprise#1753).** A signed-in person gets `list_playbooks`, `run_playbook`, `ask` and `get_result`, and nothing else. `agent` may be left out: one usable agent is used, several are named for the app to choose from, none is said. An agent is usable when the person can already use it in Trinity and its connector is on. The list is read at each call, so an ended share counts at once.
  - **Refusals are sentences.** Each named refusal (no access, stopped, starting, refused for who the turn is for, limit, terms, signed out, not readable) is one fixed sentence. "Try again" is said only where nothing can have run.
  - **Sharing (trinity-enterprise#1753).** The owner turns the connector on without making a key and copies the address from the connector panel. Off means off for both: signed in or with a key.
  - **The chat limit.** A signed-in person's chat counts against the same per-person, per-agent limits as the Workspace chat door (`services/person_chat_limit.py`, `PORTAL_CHAT_BURST_LIMIT` and `PORTAL_CHAT_HOURLY_LIMIT`): one budget for both. Past it the call is refused with 429 `too_many_messages` before anything runs, and the connector tool tells the app to try again later.
  - **One entry.** `dependencies._resolve_platform_credential` is the only place a token becomes a principal, and only together with the MCP server's internal secret: a token is issued for the MCP address and is worth nothing at the API by itself. 401 signs the app in again; 503 (the answer could not be read) does not.
  - **The pointer.** A 401 to a caller outside the server carries `WWW-Authenticate: Bearer resource_metadata="…"` while sign-in is offered at that address. There, a call without a credential gets this 401 before the inline sign-in (§7.6) would open a session; at any other address §7.6 works as before. A call with a valid key is not affected. A caller on this computer's loopback or on the agent network is never pointed anywhere.
  - **Addresses come from configuration**: the saved MCP address, else the instance's own public address. A request's Host chooses among them and never builds one.
  - **A run remembers the sign-in, not a key.** The run row's key column holds `signin:<id>` for such a run. It is never looked up as an MCP key, never shown as one, and is filed in the audit log under the account (`details.sign_in_grant`). The run page says `Signed in from: <host>`.
  - **Ends.** Suspension refuses at the next call. A password change with "revoke keys" ticked also ends the person's app sign-ins; without it the answer says how many app connections still work (`apps_connected`).
- **Tests**: `tests/unit/test_ent1752_sign_in_gate.py`, `tests/unit/test_ent1752_sign_in_chat_limit.py`, `tests/unit/test_ent1752_sign_in_route_walk.py`, `tests/unit/test_ent1752_run_key_readers.py`, `tests/unit/test_ent1752_grant_in_run_row.py`, `tests/unit/test_sign_in_token.py`, `tests/unit/test_sign_in_page_headers.py`, `tests/unit/test_public_document_fetch.py`, `src/mcp-server/src/sign-in.test.ts`, `src/mcp-server/src/sign-in-token.test.ts`, `tests/unit/test_ent1753_sign_in_part_two.py`, `tests/unit/test_ent1753_agent_not_running.py`, `tests/unit/test_ent1753_connector_off.py`, `src/mcp-server/src/connector-sign-in.test.ts`.

### 7.10 Connect my computer (ent#1912)

- **Status**: 🚧 Built on the feature branch; the plugin shortcut and the hosted start file follow separately.
- **Description**: a signed-in person presses **Connect my computer** in Settings → MCP Keys and gets one line to paste into the coding agent on their computer. The agent reads the instance's instructions and makes one call that trades a one-time code for a new MCP key, which it writes to its own settings without ever showing it. No email, no plugin needed, no schema change.
- **Rules**:
  - **Issue.** `POST /api/mcp/connect-codes`, `require_interactive` (a JWT session only, the gate of `POST /api/mcp/keys`). Refused while External MCP access is off (`external_mcp_access_off`, naming who set it), 5 per person per 10 minutes, 503 `connect_unavailable` when Redis is unreachable. Answer: the code, its expiry, the line and the plugin shortcut, `Cache-Control: no-store`.
  - **The code.** `TTTT-XXXXX-XXXXX-XXXXX-XXXXX`, Crockford base32; `TTTT` is a non-secret instance tag (so a foreign code is refused by name), then 100 random bits. Ten minutes, single use, one live code per person (a new one marks the old one replaced). Stored in Redis only as its SHA-256; the plaintext goes once to the issuing browser.
  - **Exchange.** `POST /api/mcp/connect`, **unauthenticated**: the code is the credential. Fixed order, nothing before the consume spends the code: per-IP budget (10 per 10 minutes) → shape, then instance tag → computer name (1–64 characters, no control characters, none of `< > " ' \``) → External MCP access on (refused with the one generic sentence; who or which feature set the switch is said only on the signed-in issue route) → the atomic Lua consume → the person re-checked (exists, not suspended, not Workspace-only, the issuing session not signed out) → one key minted.
  - **What it mints.** Exactly one key of scope `user`, owned by the person who issued the code, named after the computer. Scope, owner and count are fixed by the server and never read from the body. A repeat connect from the same computer makes a new key and leaves the old one.
  - **The instructions.** `GET /api/mcp/connect/instructions`, unauthenticated, `Cache-Control: no-store`, static markdown apart from the instance address, no secret. The address is the instance's configured one (`FRONTEND_URL`, the resolver the issue route uses), never the request's Host; with none configured the steps carry a placeholder and tell the agent to use the address from its line: one script makes the call, writes the key into the agent's user-level MCP settings with mode `0600`, and prints only `connected` or the refusal; the key never appears in the chat, a tool input or a command line.
  - **Refusals** are `{"detail": {"code", "message"}}`: `connect_code_malformed`, `connect_code_other_instance`, `computer_name_invalid`, `external_mcp_access_off`, `external_mcp_access_unverified`, `connect_code_unknown`, `connect_code_expired`, `connect_code_used`, `connect_code_replaced`, `connect_code_revoked`, `workspace_only`, `connect_rate_limited`, `connect_unavailable`, `connect_failed`. Nothing is created on any refusal.
  - **Audit.** `MCP_OPERATION` rows `connect_code_issue`, `connect_code_exchange`, `key_create` (`source: connect_code`) and `connect_code_refused` once a real record matched; malformed, unknown and foreign codes are logged at info only. The code, its full hash and the key are never logged.
  - **Reusable step (#1930).** The exchange's last two steps (re-check the person, then mint one `user` key and audit it) are one service function, `mcp_connect_service.complete_exchange`, taking the `key_create` audit `source` and an optional key `description` (default: the connect description). `issue_code` takes an optional session (`jti` / `iat_ms`) and `replace_live`; with `replace_live=False` a new code leaves the person's own live code alone. The connect route calls them with its own values, so its behaviour is unchanged.
  - **UI.** One secondary button in the MCP Keys pane's header, nothing else on the pane; everything else is said inside the dialog after the press (the line, Copy, a plain-text countdown, a new code, the shortcut under a closed disclosure, the outside-access, Workspace-only and private-instance notes, each refusal as a plain sentence). The key list refreshes when the dialog closes.
- **Tests**: `tests/unit/test_ent1912_connect_code_service.py`, `tests/unit/test_ent1912_connect_routes.py`, `tests/unit/test_ent1912_connect_instructions.py`, `tests/unit/test_1930_connect_exchange_seam.py`, `src/frontend/tests/unit/connectComputer.spec.js`, `src/frontend/tests/unit/connectComputer.mount.spec.js`
- **Flow**: `docs/memory/feature-flows/connect-my-computer.md`

---

## 32. A2A Agent Discoverability (#737)

### 32.1 A2A Agent Card Endpoint (#737 — Phase 1)
- **Status**: ✅ Implemented (Phase 1)
- **Implements**: Issue #737
- **Description**: Each Trinity agent exposes an A2A-protocol Agent
  Card so external orchestrators (AWS Bedrock, Azure Copilot, Google
  ADK) can discover its identity, skills, and auth requirements
  without knowing Trinity's internal API. A2A is Google's open
  agent-interoperability protocol (https://google.github.io/A2A/).
- **Endpoint**: `GET /api/agents/{name}/a2a/agent-card` — returns a
  card built from the agent's `template.yaml` (`name`, `description`,
  `version`, `skills[]` mapped from `capabilities[]` with
  `use_cases[]` as examples) plus declared
  `securitySchemes.bearerAuth` (Trinity MCP API key) and
  `capabilities.streaming = true`. Auth-gated by `AuthorizedAgentByName`.
- **Protocol version**: `protocolVersion: "0.3.0"` (ent#157). The
  earlier `"1.0"` was a placeholder with no endpoint behind it; the
  card now points at a JSON-RPC server that speaks the v0.3.x method
  set, so the advertised version has to match what answers.
- **Behavior**: card data fetched from the agent-server's
  `/api/template/info`; falls back to Docker labels when the agent
  is stopped or unreachable (never 5xx's). The `url` field points at
  `POST /a2a/{name}` — the JSON-RPC task endpoint (§32.2) — replacing
  the public-chat placeholder it carried before that endpoint existed.
- **Phase 2 (deferred)**: Redis caching of the card; auth-gated
  extended card with internal endpoint URLs + full skill schemas; MCP
  `get_agent_card` tool. (The host-root well-known route and the
  JSON-RPC server this card addresses shipped in §32.2.)
- **Known limit (trinity-enterprise#584)**: everywhere else in the
  platform `capabilities:` are template tags and a capability is
  described once, by its skill's SKILL.md `description:`
  ([skills.md §23](skills.md)). The card still builds `skills[]` from
  the tags (id = name = the tag, each carrying the agent's
  description). Moving it to the agent's skills, and remapping curated
  tag lists (§32.4), is trinity-enterprise#178.

### 32.2 A2A Inbound Server — public card + JSON-RPC/SSE (ent#157)
- **Status**: 🚧 In Progress
- **Implements**: trinity-enterprise#157
- **Description**: The serving half of A2A — §32.1 describes an agent,
  this lets an external orchestrator *task* it. A spec-shaped public
  discovery route plus a JSON-RPC 2.0 task endpoint, so an A2A client
  discovers a Trinity agent and drives it with no Trinity-specific code.
- **FR-1 — Exposure is opt-in, default OFF**: `agent_ownership.a2a_exposed
  INTEGER DEFAULT 0`. Nothing is publicly reachable until an owner
  turns it on. Dual-track migration (SQLite
  `agent_ownership_a2a_exposed` + Alembic `0024`).
- **FR-2 — Public discovery route**: `GET /a2a/{name}/.well-known/agent-card.json`
  (unauthenticated, prefix-less `a2a_server_router`). Non-exposed,
  non-existent, and inaccessible agents return a **uniform 404** so the
  public surface is not an enumeration oracle (Invariant #8).
- **FR-3 — JSON-RPC task endpoint**: `POST /a2a/{name}` — `message/send`,
  `message/stream` (SSE), `tasks/get`, `tasks/cancel`;
  `tasks/resubscribe` returns an explicit unsupported error. Bearer auth
  is a Trinity MCP API key, fail-closed 401 before any envelope parse.
  A bearer `tasks/get` / `tasks/cancel` answers only for a task that same
  credential started through A2A (`triggered_by='a2a'`, its user id AND key
  id; #3751) — owner, admin and sibling keys of one owner get the unknown-id
  `Task not found`. AAuth callers are bound by `execution_owned_by`, payers by
  the payer binding. This scopes the A2A task handle; the REST execution
  routes are scoped separately (trinity-enterprise#875).
  Protocol errors ride the JSON-RPC envelope at HTTP 200; auth is the
  deliberate exception.
- **FR-4 — Per-caller dedup (Invariant #18)**: a repeated `messageId`
  must not double-execute, but `messageId` is **peer-controlled**,
  auto-generated by SDKs, and the spec only requires uniqueness *per
  client* — so the dedup scope is keyed on `(agent, caller principal)`,
  never the agent alone. An agent-only scope lets one caller's
  `messageId` resolve to another caller's stored snapshot, disclosing
  the agent's response text and silently skipping the second caller's
  task. The principal prefers the MCP key id over the username, because
  agent-scoped keys all resolve to a single owner user.
- **FR-5 — Public route is rate limited**: the discovery route is
  unauthenticated and its URL is published by design, while each hit
  costs a DB read, a live Docker API call, and an HTTP call into the
  container. Per-IP limit (60/min) enforced **before** that work, via
  the shared `services/rate_limiter` and the trusted-proxy-aware client
  IP. The JSON-RPC body is capped before parsing.
- **FR-6 — Cancellation is honest**: `tasks/cancel` reports what
  actually happened — a queued row cancels through the backlog CAS, a
  terminal row returns `TaskNotCancelable`, and a failed terminate is
  surfaced rather than reported as success. Telling a caller "canceled"
  for a task that later drains, runs, and bills is a correctness bug,
  not a cosmetic one (cf. #1082 status-as-projection).
- **FR-7 — Allow-list seam (open-core)**: `services/a2a_gate.py` lets a
  registered provider further restrict *which* caller identities may
  task an exposed agent. OSS registers none → any authenticated
  owner/shared caller is allowed. The gate **fails open** — a provider
  error never blocks an authenticated caller — so it is a restriction
  layered on authentication, not a security boundary. The identity
  compared is the caller's account email (username fallback).
- **FR-8 — A long turn answers `working`, never a timeout (#3749)**:
  `message/send` holds the request for at most
  `A2A_SEND_WORKING_AFTER_SECONDS` (25 s, strictly under the bundled client's
  30 s `A2A_RPC_TIMEOUT`). A longer turn answers a `working` (or `submitted`)
  Task carrying the execution id, which is minted before dispatch. The caller
  polls `tasks/get`. The turn itself is never cancelled by the budget or by a
  client disconnect, and the idempotency claim is completed once, at the
  terminal. A re-send of the running `messageId` answers from the row.
  `configuration.blocking` is honoured (`true` = whole turn, `false` = at the
  mint, absent = budget). Inside the budget the response is byte-identical to
  before. A gate-refused row (`skipped`) reads as `rejected`, never `working`.
- **Front door**: nginx proxies `/a2a/` to the backend with SSE
  buffering off, so external clients reach Trinity through the same
  door as `/api/` rather than `:8000` directly.
- **Flow**: `docs/memory/feature-flows/a2a-inbound-server.md`

### 32.3 A2A Control over MCP (ent#160)
- **Status**: 🚧 In Progress
- **Implements**: trinity-enterprise#160
- **Description**: Manage A2A exposure, inspect the card, and edit the
  inbound allow-list from an MCP client — so an operator configures
  interop without the web UI. Tools live in `src/mcp-server/src/tools/a2a.ts`
  (Invariant #13: backend router + MCP tool stay in sync).
- **Surface**: read the exposure state, card URL, advertised skills,
  allow-list, and registered outbound endpoints; toggle exposure; add
  and remove inbound identities. Mutating tools are owner-gated **and
  human-only** (`reject_agent_principal`) at the backend.
- **Outbound control is not part of this plane (ent#761)**: the three
  endpoint-registry tools (`register_a2a_endpoint` / `list_a2a_endpoints` /
  `remove_a2a_endpoint`) address the **OSS** platform-wide outbound endpoint
  store through `GET/PUT /api/settings/a2a-endpoints` and
  `DELETE /api/settings/a2a-endpoints/{ref}` (§32.5 FR-2) — the only store
  the runtime call resolves against on every build. They are available in
  **every** edition, are **admin**-tier and human-only rather than
  owner-tier (a platform-scope write grants a credentialed egress target to
  every agent on the instance — Invariant #8's grant-vs-use line), and
  carry a status-based error mapper on which `not_entitled` is structurally
  unreachable: the previous body-text mapper inferred that flag from any 403
  mentioning `a2a`, i.e. it told an operator to buy a licence for what was
  really an auth refusal. `agent_name` is accepted and ignored on all three
  (the store is not per-agent); keeping it required invited a caller to
  register under one name, list under another, see the same rows and report
  a cross-agent leak. The entitled management plane this section describes
  is therefore exposure + card + inbound allow-list only.
- **Agent-key gating — corrected (#736)**: an earlier revision of this
  section claimed the MCP layer applied "the same `{self} ∪ permitted`
  gate for agent-scoped keys as the rest of the tool surface". It did
  not: `tools/a2a.ts` contained no `checkAgentAccess` and relied wholly
  on the backend's owner gate. That was doc/code drift, and it was not
  harmless — the backend resolves an agent-scoped key to its OWNER, so
  the **reads** (`get_agent_a2a_config`, `list_a2a_endpoints`) let any
  agent enumerate a *sibling* agent's registered outbound endpoint URLs.
  #736 adds the `{self} ∪ permitted` gate to those two read tools, which
  is what this bullet now describes. The mutating tools need no such
  gate: `reject_agent_principal` at the backend already refuses every
  agent principal outright. **Amended by ent#761** for
  `list_a2a_endpoints` only: its route became the admin + human-only
  settings read, so the MCP layer refuses an agent-scoped key outright
  instead of running the `{self} ∪ permitted` lookup — against a
  platform-scope list "sibling" has no meaning, and the narrower check
  denied a strict subset of what the backend denies while costing a round
  trip. An inert check is worse than none, because the next reader
  believes it does something. `get_agent_a2a_config` keeps the gate
  unchanged.
- **Note on the runtime call**: `call_a2a_agent` / `get_a2a_task` are
  **not** part of this management plane — see §32.5. Their MCP-layer gate
  is deliberately **self-only**, not `{self} ∪ permitted`, because the
  backend route is self-only (§32.5 FR-10) and a wider MCP check would be
  inert.
- **UI counterpart**: `components/A2aPanel.vue` on the agent's Sharing
  tab.

### 32.4 A2A Exposed-Skills Filter (ent#180)
- **Status**: 🚧 In Progress
- **Implements**: trinity-enterprise#180
- **Description**: Let an operator choose which of an agent's skills its
  A2A card advertises. §32.1 maps every `template.yaml capabilities[]`
  tag into the card's `skills[]` with no filter, and §32.2's discovery
  route is unauthenticated — so today an exposed agent's full capability
  list is world-readable. This narrows what the outside is told.
- **FR-1 — Disclosure control, NOT an invocation boundary**: the card's
  `skills[]` is advertisement. Inbound `message/send` dispatches
  free-form text via `execute_task(triggered_by="a2a")`; there is no
  per-skill routing, so filtering changes what an orchestrator **sees**,
  never what it may **ask for**. Documented in these words on the config
  surface too — a filter that operators mistake for an invocation gate is
  a control that looks like security and is not. Constraining what an
  external caller can actually reach is a separate concern (the
  `allowed_tools`/guardrails primitives) and is deliberately out of scope.
- **FR-2 — Default is unchanged behaviour**: no configuration ⇒ advertise
  every capability, exactly as §32.1 does today. Exposure is already an
  explicit opt-in (§32.2 FR-1), so an exposed agent's card stays
  byte-identical across the upgrade. A stored **empty list** is distinct
  from *no configuration*: it means "advertise nothing", an explicit
  operator choice, not a default.
- **FR-3 — Both card surfaces agree**: the filter applies to the public
  well-known card and the authenticated per-agent card alike. Two
  surfaces answering "what does this agent do?" differently is a bug —
  the owner's management view of what is *available to select* comes from
  the config surface, not from the card.
- **FR-4 — Stale tags are inert**: a stored selection naming a capability
  the template no longer declares is ignored, never advertised. The
  config outlives any given `template.yaml`, so the template stays the
  source of truth for what exists; the selection only ever subtracts.
- **FR-5 — Filter seam (open-core)**: extends the §32.2 FR-7 seam
  (`services/a2a_gate.py`) rather than adding a module — a registered
  provider answers "which skills may this agent advertise?"; OSS
  registers none, so the card is unfiltered and OSS behaviour is
  unchanged by construction. Consistent with FR-2, a provider error
  **fails open** (advertise all) and logs at WARNING: the seam's
  availability bias, and the honest trade for a control that is
  explicitly not a security boundary — failing closed would silently
  empty a card and break discovery invisibly.
- **Flow**: `docs/memory/feature-flows/a2a-inbound-server.md`

### 32.5 A2A Outbound Calls — `call_a2a_agent` (#736)
- **Status**: 🚧 In Progress
- **Implements**: abilityai/trinity#736 (epic trinity-enterprise#156)
- **Description**: The runtime half of A2A. §32.2 makes a Trinity agent
  *reachable*; this makes it a *caller* — a Trinity agent asks Trinity to
  task an external A2A agent (Google ADK, LangChain, AWS Bedrock, a remote
  Trinity) and gets the result back in the same tool call. Two MCP tools,
  `call_a2a_agent` and `get_a2a_task`; one backend route pair; no
  agent-server involvement (the egress is backend → internet, never
  through the agent container).
- **Open-core**: **OSS-core, by owner ruling** — the parent epic records
  *"Outbound = OSS. A Trinity agent calling out to an external A2A agent
  (#736) stays open-core."* There is therefore **no `requires_entitlement`
  anywhere on the call path**, and the OSS build ships its own target
  registry (FR-2) so the tool is functional, not merely ungated. Recorded
  here so the ruling is never re-inferred from the fact that it merged
  (the ent#326 / ent#384 discipline).

#### FR-1 — The caller never supplies a URL
The tool signature is `call_a2a_agent(agent_name, endpoint, message, …)`,
where `endpoint` is the **name or id of a pre-registered endpoint**, not a
URL. The issue's filed AC1 (`call_a2a_agent(agent_card_url, …)`) is
**rejected**: an agent's parameters are LLM-generated and prompt-injectable,
so a URL parameter turns any document the agent reads into an authenticated,
credentialed, server-side request to an attacker-chosen address — from inside
the platform network, where Redis, the Docker socket and cloud metadata live.
No IP filtering makes that safe, because filtering is a blocklist race (DNS
rebinding, CGNAT, IPv6-mapped forms, redirect chains) while a registry is a
whitelist of things a human deliberately typed. The **cost is stated**: an
agent cannot discover-and-call a novel A2A peer at runtime; an operator
registers it first.

#### FR-2 — Two target sources, one seam; OSS owns a real one
`services/a2a_outbound.py` is a provider seam mirroring `a2a_gate.py`'s
registration shape with **inverted failure semantics**: `a2a_gate` fails
OPEN and its docstring says that is acceptable *because it is not a
security boundary*; this one **is** one, so no provider, a provider that
raises, and a provider that returns a malformed object all **refuse**.
- **OSS provider (shipped)**: admin-managed named endpoints in
  `system_settings`, each credential wrapped in an AES-256-GCM envelope —
  the location Invariant #12 already blesses for
  `elevenlabs_api_key_encrypted`. **No new table, no migration, no Alembic
  revision.** Managed by one admin-only + human-only settings route, and
  since ent#761 that route is also what the MCP control tools drive
  (`register_a2a_endpoint` / `list_a2a_endpoints` / `remove_a2a_endpoint`,
  §32.3) — one store per question, so the tool that registers a target and
  the resolver the runtime uses can no longer disagree. The `PUT` response
  reports the outbound switch state (`enabled`) the `GET` has always
  carried, because the switch defaults OFF: an operator who registers an
  endpoint on a fresh install would otherwise get a complete-looking
  registration and a dead call path, and the tool layer turns that into the
  one admin step that fixes it (FR-11 default unchanged).
- **Enterprise provider (future)**: a private module may register a provider
  that takes precedence and scope endpoints per agent. OSS ships a working
  source rather than only the seam because a seam with no registered provider
  resolves nothing, i.e. the tool would answer "no targets configured" on every
  install — which is not what "outbound = OSS" can mean.
- Resolution is **platform-scope** in OSS: a named endpoint is available to
  every agent on the instance. Per-agent scoping is the enterprise delta.
  Because of that scope the control tools accept `agent_name` and ignore it,
  and the write tier is **admin** rather than owner: registering is a
  fleet-wide grant of a credentialed egress target, not an agent setting.

#### FR-3 — Every URL is SSRF-validated at CALL time, wherever it came from
Registration validates a URL with `startswith("http://") or
startswith("https://")` and a length cap — no SSRF check, and plain `http://`
is accepted. "It is in the registry" therefore does **not** mean "safe to
fetch". `utils/url_validation.validate_a2a_endpoint_url` runs on every call:
HTTPS only (an `http://` row is refused at *use*, with a message telling the
operator to re-register — never silently upgraded), ≤2048 chars, no userinfo
(refused, never stripped), IDNA/A-label normalised **once** so the parser and
the resolver cannot disagree about which host was approved, and every address
`getaddrinfo` returns must be public — one private/loopback/reserved/
link-local/multicast/unspecified/CGNAT record fails the whole endpoint. DNS
failure is fatal. Refusal messages are fixed strings and **never** contain a
resolved address (an operator-visible message that echoes an internal IP is a
topology oracle).

#### FR-4 — DNS rebinding is closed by connect-time IP pinning, not accepted
The sibling `validate_template_registry_url` records rebinding as an accepted
residual; that is right for a display-only catalog and **wrong here, because
this request carries a credential**. One resolution produces one validated IP;
both hops connect to that IP while presenting the original hostname for `Host`,
SNI **and certificate verification**, so TLS still authenticates the registered
name. Stated trade: pinning one address means a host whose selected A record is
down fails even though its siblings are up.

#### FR-5 — Credentials come from the registry, and registering is a trust decision
The credential is bound to the registry entry, decrypted server-side, and
attached as `Authorization: Bearer` on the RPC POST **only**. The card fetch is
uncredentialed. The issue's AC3 (`A2A_{DOMAIN}_TOKEN` in the calling agent's
`.env`, selected by card domain) is **rejected**: `.env` is agent-writable, so
the agent could plant a credential; domain-keyed selection lets a
remote-controlled string answer "which secret do I send?"; and reading it would
mean `docker exec`ing plaintext into backend memory on every call when Trinity
already has encrypted server-side storage for exactly this.

**Disclosed honestly**: the sanitiser removes the *literal* credential from
anything returned. A cooperating remote that base64s, splits or rot13s it
defeats that, and no programmatic control fixes it. **Registering an endpoint
grants that endpoint the ability to exfiltrate its own credential.** This is
stated on the settings surface and in the user doc, because it reframes
registration as what it actually is — a trust decision about a peer.

#### FR-5a — A reference deletes exactly what it resolves (#2174)
An endpoint reference is an id **or** a name, and nothing enforces uniqueness
*across* those two namespaces: ids are visible in the admin `GET`, so naming one
endpoint after another's id is an ordinary, permitted operation. `remove_endpoint`
filtered out **every** record matching on either field, so one single-target
`DELETE /api/settings/a2a-endpoints/{ref}` could destroy two endpoints — taking a
partner credential the operator may hold no other copy of — while the route
returned one success and the collaterally-deleted endpoint's next call failed
`endpoint_not_found`, which reads as a registration problem rather than a deletion.

Resolution and deletion therefore share ONE predicate and are both
**first-match-wins**: a ref deletes precisely the record it resolves to, and the
delete removes at most one record per call. Refusing an ambiguous ref was the
alternative and is rejected — with no rename path it strands the operator in a
state they can reach and cannot leave, and it leaves the destructive behaviour in
place for every collision already stored.

Additionally, a **new** endpoint may not take an existing endpoint's id as its
name (422), which stops the collision at the source. The guard is create-path only:
an already-stored collision stays editable and removable, or it would strand the
operator in exactly the state it exists to prevent. Note the deliberate asymmetry —
`upsert_endpoint` is update-**by-name** (its shipped contract), while resolve and
remove are by id-or-name, so for a colliding string the update edits the record
*named* that and the delete reaches the id-owning one first. Both are documented;
neither is destructive.

#### FR-4a — Port normalisation happens once (ent#398)
The port of an endpoint authority is read by validation, by connection pinning and
by the card's origin comparison. Each spelled its own normalisation, and they
disagreed on `:0`: the validator coalesced it to the scheme default
(`parsed.port or 443` — `0` is falsy), `_pinned_url` dropped it and therefore
connected to 443, and `_same_origin` compared it literally as port 0. A `:0`
endpoint validated, would have connected correctly, and was then permanently
refused `card_origin_mismatch` against any card declaring the ordinary form —
fail-closed, but permanently broken with a reason code pointing at the wrong thing.

All three now consume `utils.url_validation.effective_port(port, scheme)`: `0` and
absent both mean the scheme default (port 0 is not a connectable destination, and
browsers refuse `:0` rather than dialing it), an explicit port is preserved, and an
unknown scheme yields `None` for the caller to interpret. The default-port
equivalence FR-2 relies on — Trinity's own card emits no explicit port, so
`https://h` and `https://h:443` must be one origin — is preserved and pinned by
test. `_pinned_url` now omits a port equal to the scheme default rather than
spelling it out (same destination, consistent with that equivalence); the `Host`
header still reflects what the operator typed, which is the one place an explicit
`:443` is observable to a peer.

#### FR-4b — Origin comparison normalises IP literals (ent#399)
`_same_origin` compared `urlsplit().hostname` textually and its docstring claimed
otherwise ("IPv6 bracket forms compared after normalisation"). `canonical_host`
leaves a literal untouched — `idna.encode` rejects it and the ASCII fallback
returns it verbatim — so `[2606:4700:4700::1111]` and
`[2606:4700:4700:0:0:0:0:1111]`, one address written two ways, were refused
`card_origin_mismatch`. Fail-closed, but an IPv6-literal endpoint was unusable
whenever the peer's card and the registration spelled the address differently,
which they have no reason to agree on. The docstring asserting a property the code
lacked is the other half of the defect: it is what the next reader builds on.

`utils.url_validation.canonical_origin_host` is now the origin key: an IP literal
is parsed through `ipaddress` and compared in canonical form, a name still goes
through `canonical_host` (UTS-46 IDNA, SV-7), and anything neither path can
canonicalise falls back to the existing textual comparison so an unusual host stays
comparable to itself. A **scope id is part of the key** (`fe80::1%eth0` ≠
`fe80::1%eth1`), and the ambiguous IPv4 spellings (leading zeros, integer forms)
are *refused* by `ipaddress` rather than folded, so the normalisation can never
equate two addresses a resolver would treat differently. The card stays a hint: a
card declaring a different address, port or scheme is still refused.

#### FR-5b — A blank credential means "leave it alone", in every spelling (#2175 F5b)
`upsert_endpoint` documents three credential paths — omit (leave), set,
`clear_credential` (remove). A whitespace-only value was a fourth: it skipped the
header-safety check (`if credential.strip() and …`) and then took the
`elif credential:` branch, because `"   "` is truthy, writing `""`. So `None` and
`""` preserved the stored secret while `"   "` destroyed it. Not reachable over
HTTP (`A2AOutboundEndpointUpsert._validate_credential` normalises a blank
`SecretStr` to `None`, so the API surface is honest) — a public-module-function
defect, over a partner secret the caller may hold no other copy of.

Every blank spelling now collapses to `None` in ONE normalisation applied after
the validity checks and before either write path, so a future third write site
cannot reintroduce the fourth path. `clear_credential` stays the only removal
path. The length cap is still measured on the raw value, so the bound an operator
is told about does not move when their secret carries surrounding whitespace, and
the header-safety guard still refuses a credential with an *interior* space —
only an entirely blank one is "leave it alone".

#### FR-3a — A refusal's reason is set where it is raised (ent#397)
`validate_a2a_endpoint_url` reconstructed its machine-readable `reason` by
substring-matching its own human message — the fragility `A2AEndpointUrlError`'s
docstring warns about. The DNS-failure message interpolates the hostname and
`canonical_host` passes hosts containing spaces, so a host spelled
`an internal address.example` that merely failed to resolve was reported
`endpoint_private_address`. No bypass (both refusals carry the same HTTP status),
but the operator is told the opposite of what happened and a consumer branching
on `reason` branches wrongly.

`_validate_public_https_url` now raises `PublicUrlRefusal(kind, message)` at each
of its refusal sites (`invalid` / `not_https` / `credentials` / `private_address`
/ `dns_failure`), and the A2A wrapper maps kind → reason through one table. The
message is free to be reworded; the code is not free to change meaning.
`PublicUrlRefusal` subclasses `ValueError`, so the template-registry validator —
which lets it propagate — is unchanged in type and text. A `ValueError` raised
without a kind still becomes `endpoint_invalid`: honest about not knowing, rather
than guessing from prose. Messages still never echo a resolved address (the
topology-oracle property), and the DNS message still names the host the operator
typed, which is the point of interpolating it.

#### FR-6 — `message/send` only; no SSE; no fake `stream` parameter
Filed AC4 (stream token chunks back to the calling agent over SSE) is
**rejected**: an MCP tool call is one request and one response — a FastMCP
`execute()` returns a string, so there is no channel for chunks to reach the
calling agent's turn. It would also buy nothing against the primary target:
Trinity's own `message/stream` awaits the whole atomic agent turn and emits
exactly two events. A `stream` parameter is **not accepted at all** — a
parameter that is accepted and silently does not stream is a lie in a schema
agents read.

#### FR-7 — Long remote work returns a handle; no Trinity execution row
A non-terminal remote task returns `state` + `task_id` + `context_id`, and
`get_a2a_task` issues `tasks/get` against the same resolved endpoint. Filed AC6
(Redis `a2a:task:{taskId}` + an `execution_id` for `get_execution_result`) is
**rejected**: `get_execution_result` reads `schedule_executions`, i.e.
executions *of Trinity agents*. Minting a row for an external call would pollute
fleet cost/analytics (EXEC-022, §Overview analytics), capacity accounting, and
the canary invariants that reason about `running` rows (E-01/E-05). No new
`triggered_by` value is created, so `_VALID_TRIGGERS` / `_TRIGGER_BUCKETS` /
`_AUTONOMOUS_TRIGGERS` are correctly untouched — a later revision that mints a
row must update all three.

#### FR-8 — Dedup is best-effort and agent-cooperative, not at-most-once
Wired to `effect_guard` (#1084), the fifth sink, because an outbound A2A call is
an irreversible external effect in the same class as `send_message` /
`call_user` / `share_file`. Invariant #18 does not apply — no execution is
created.
- **Identity is `{endpoint_id, resolved_url, context_id, task_id}` and
  `dedup_label` is a REQUIRED tool parameter.** Keying on the endpoint alone
  (the `send_message` shape) is correct for a notification sink and **wrong for
  a request/response conversation**: a second call to the same endpoint with a
  *different message* would read as a completed replay and return the answer to
  the **first** question, with no error and no log. The message body is
  deliberately **not** in the key (#1084's rule — an LLM-generated body is
  non-deterministic across a re-run and would defeat re-delivery dedup entirely).
- `execution_id` is an agent-supplied parameter and the guard **fails open when
  it is absent**, so this is honest best-effort, not a guarantee. It is the
  fifth sink with that shape, enlarging the debt architecture.md already names
  as a blocking prerequisite for pull-mode default-ON.
- An in-flight duplicate raises → **409**, never a silent skip.

#### FR-9 — Caps, deadlines and a fleet bound
Card fetch ≤256 KiB, RPC response ≤1 MiB, outbound message ≤100 000 chars, text
returned to the agent ≤32 KiB with an explicit truncation marker (the agent's
context window is the real budget). Bodies are read with `httpx.AsyncClient` +
`aiter_raw()` under a running wire-byte total; any `Content-Encoding` other than
`identity` is **refused, not decoded** (measured: 199 KiB gzip → ~458 MB decoded
allocation); a 3xx is a **failure, not a hop**, on both hops; `trust_env=False`
so `HTTP_PROXY`/`HTTPS_PROXY` cannot make the validated target irrelevant (the
CA env vars are re-honoured explicitly, since `trust_env=False` would otherwise
silently drop `SSL_CERT_FILE`). The RPC timeout is **30 s**, well below the MCP
client's own 30–60 s gateway abort, plus a **total wall-clock deadline** —
httpx's `read` timeout is per-read, so a trickle-feeding tarpit resets it
forever and stays under the byte cap. DNS resolution runs off the event loop
(`asyncio.to_thread`): a synchronous `getaddrinfo` on a per-call agent path
freezes an entire worker's loop, which no per-agent rate limit bounds. Bounds
are **per-agent 30/60 s AND a fleet-wide Redis key** — a per-process semaphore
would be per-worker (prod runs `--workers 2`) and blocking on one recreates the
coroutine hold it prevents.
**These constants are deliberately not settings-backed** — do not "promote" them.

#### FR-10 — Authorization: use, not grant
MCP advertisement is the `operatorOnly` **allowlist** (`{user, agent, system}`),
so connector and anonymous sessions cannot see or call the tools. The backend
route is `AuthorizedAgentByName` **plus an agent-scoped self-check** — an agent
key may call only **as itself**. Note precisely what that buys under the OSS
provider, because the obvious reading is wrong: endpoints there are
**platform-scope**, so there is no "own" versus "neighbour" credential to
protect — every agent may name every registered endpoint. What the self-check
protects is **attribution**: the rate-limit key, the audit row and the
`agent_activities` row all name the agent that actually spent the call, and a
sibling cannot launder its egress through a neighbour's name. It also holds the
line for a future per-agent provider, where the obvious reading becomes the
literal one. `reject_agent_principal`
is deliberately **not** used: this is a *use* of a capability an admin already
granted by registering the endpoint, not a *grant* (the Invariant #8 line).
Registration itself stays admin + human-only. The MCP-layer check is **self-only
for `scope === "agent"`**, matching the backend exactly — a `{self} ∪ permitted`
check there would deny a strict subset of what the backend denies, i.e. block
nothing while costing a `getPermittedAgents` round-trip per call.

#### FR-11 — Kill switch, default OFF
`A2A_OUTBOUND_ENABLED` resolves `system_settings` row → env → **OFF**, the
brain-orb shape, so an admin can flip it with no restart and a compose gap can
never make it unreachable. Both routes **404** when off (Trinity's "capability
not present" answer), and `a2a_outbound_available` is surfaced in
`GET /api/settings/feature-flags`. The env leg is wired into **both** compose
files and `.env.example` in the same change — six recorded recurrences of a knob
shipping inert say that is not optional. This is the platform's first
backend-executed, credentialed, agent-triggerable outbound fetcher; every
comparable surface (`DISPATCH_ASYNC`, `CANARY_ENABLED`, `VOIP_ENABLED`,
`MCP_INLINE_AUTH_ENABLED`, `BRAIN_ORB_*`) ships default-OFF.

**Degradation under infrastructure loss, stated rather than emergent.** The two
bounds on this path do **not** share a failure domain, so the "lose Redis, lose
both" reading is wrong in both halves. `rate_limiter` fails *soft*, not open: a
Redis outage drops it to a bounded per-worker in-process sliding window
(`_check_inprocess`), so the limit survives and only its scope narrows from
fleet-wide to per-worker — `--workers 2` means an effective 2x, not unbounded.
`idempotency_service` is not on Redis at all: `effect_guard` claims rows in the
`idempotency_keys` **table**, so dedup is unaffected by a Redis outage and fails
open only when a DB write fails, at which point the platform is already down.
The genuine fail-open on this path is the one FR-8 names — `execution_id` is an
agent-supplied parameter and the guard fails open when it is absent — and that,
not a Redis outage, is where the residual lives. The kill switch remains the
control an operator reaches for, but it is not compensating for a bound that
disappears.

#### FR-12 — Dialect is card-driven, defaulting to v0.3
The issue's *"Target v1.0 only"* is **rejected with evidence**: Trinity's own
card pins `protocolVersion: 0.3.0` and its server dispatches slash method names
(`message/send`, `tasks/get`), so a v1.0-only client **cannot talk to Trinity**
— and #738 (Trinity-to-Trinity federation), the primary consumer, is downstream
of this issue. An absent or unparseable version is treated as v0.3, which is the
spec's own back-compat rule and what makes federation work with zero
configuration. A `1.x` card is **refused** (`unsupported_protocol_version`) in
this MVP rather than guessed at: no v1.0 peer exists to test against, and FR-6
already used "untestable ⇒ do not ship it" to reject SSE. The dialect table is
documented in `services/a2a_protocol.py` so the arm is one line when a peer
exists. The negotiated dialect and the resolved RPC target are cached briefly
**per registered endpoint** — keyed on the registered URL, never on the origin,
because one host can carry several separately-registered endpoints and those are
different trust relationships with different credentials. The cache is read by
`get_a2a_task` only: a poll would otherwise pay a second full egress just to
re-read one field, while `call_a2a_agent` deliberately re-reads the card every
time so the same-origin pin is re-evaluated against fresh peer state on every
credentialed send.

#### FR-13 — The card is a hint, not an authority
ent#159 (signed cards) is `status-blocked`, and #736 does not wait for it —
because the plan removes the card's authority instead of trying to verify it. A
signature scheme whose own scope is "validate when signed, warn when unsigned"
cannot be the boundary for a credentialed fetch: an attacker simply does not
sign.
- The card's declared `url` must be **same-origin** with the registered
  endpoint (scheme + host + port, default-port-equivalent, IDNA-normalised,
  trailing dot stripped, IPv6 bracket forms equal). Trinity's own card emits no
  explicit port, so getting default-port equivalence wrong would make Trinity
  unreachable by its own rule.
- `securitySchemes` **never** selects the credential. The card cannot cause a
  different credential to be chosen, nor a credential to be attached to an
  unregistered origin.
- **Card-vs-RPC normalisation** (discovery order revised by
  trinity-enterprise#838): a registered URL that IS a card URL
  (`…/.well-known/agent-card.json`) is fetched as given and its declared `url`
  is the target. A registered URL with a path is an endpoint, and its own card,
  `{path}/.well-known/agent-card.json`, is tried first: that is where a
  per-agent server like Trinity publishes one, and Trinity serves nothing at
  its origin. Then `{scheme}://{netloc}/.well-known/agent-card.json`. Only a 404
  moves on; any other card failure is the answer. If the registered URL
  carries a path, it is accepted as the RPC target **only** when the card's
  declared `url` matches it exactly; ambiguity is refused with a named error.
- An unreachable card therefore blocks the RPC (the same-origin pin depends on
  it) — a card outage takes a healthy endpoint down, which is the fail-closed
  direction and is recorded, not hidden.
- Errors ride in the JSON-RPC body on **HTTP 200** (Trinity's own server does
  this), so the client parses the body for `error` even on 200 → **502**,
  `success: false`. A status-only check would read every remote failure as a
  success.
#### FR-14 — A priced remote is a distinct, non-retryable outcome (#3185)
`_read_capped` collapsed every HTTP ≥ 400 into `rpc_http_error` **without
reading the body**, so a remote answering **402 Payment Required** was
unreachable: the caller saw neither the price nor a way to attach a token. 402
is now its own outcome, carrying what the remote asked for.

- **Both rails are read**, because the two provider generations differ: the
  HTTP **402** on the RPC POST (preferring the base64 `payment-required`
  response header, falling back to the JSON body Trinity's own paid door emits,
  then to the status alone), and an HTTP 200 Task whose
  `status.message.metadata` carries `x402.payment.status = "payment-required"`.
  The in-band check runs **before** the task is parsed, on the send **and** the
  poll path — parsed as an ordinary task, a priced `input-required` reaches the
  agent as a prompt it polls forever.
- **Outcome vocabulary**: `payment_required` (402 at the route),
  `payment_rejected` (the in-band `payment-failed`, or a 403 to an endpoint whose
  credential kind is `payment_token`) and `rpc_forbidden` (any other 403), both
  502 so a remote's 403 is never echoed as this route's own. Every `*_http_error`
  now carries `remote_status`, so 402 ("buy this") is always distinguishable from
  403 ("top up") — and any 4xx/5xx is diagnosable.
- **402/403 are classified before the encoding and length guards.** A
  CDN-gzipped or oversized "pay me" previously reported `rpc_encoding` /
  `rpc_too_large` — an outage, for an endpoint working perfectly. The body is
  still never decoded and is bounded by a ceiling 16× tighter than the answer
  cap; when it cannot be read the outcome survives from the status alone, flagged
  `truncated`. The **card** hop is untouched: it is uncredentialed by design
  (FR-13), so a 402 there stays `card_http_error`.
- **What the agent receives is an allowlist, like the success shape.** The route
  answers 402 with `detail = {reason, message, payment, remote_status?,
  task_id?}`, and `payment = {summary, x402, truncated}` — a flat Trinity-owned
  summary plus the raw requirements object under a top-level-key allowlist, per
  leaf 512 characters, `accepts` ≤ 8, 16 KiB ceiling. Every string passes the
  credential scrubber, whose secret set is the token **and** its base64 forms
  **and** the decoded payload's long string leaves: a remote echoing the decoded
  signature back would otherwise walk past exact-value redaction of the base64
  token. The **success** response allowlist does not grow; receipts
  (`payment-completed`) are recorded on the activity row and audit details —
  money leaving must be visible to an operator — and never surfaced to the agent.
- **No automatic retry, no platform purchase.** A 402 releases the effect claim
  and is never snapshotted: a stored 402 would replay "pay me" after the operator
  paid. The MCP tools map it to `payment_required` + `payment` + `task_id` +
  `do_not_retry` (a non-JSON 402 from a proxy still carries the flag — the status
  is the fact, the body a courtesy), and the tool description names the actor,
  because `do_not_retry` with no named actor produces an agent that tries a
  different endpoint instead: relay it to a person once, then pass the returned
  `task_id` when told to try again.

#### FR-15 — The credential slot carries a KIND, inferred when omitted (#3185)
Sending an x402 token as `Authorization: Bearer …` gets a second 402 and no
explanation, so the stored record says what its credential **is**:
`credential_kind ∈ {api_key, payment_token}`, **absent ⇒ `api_key`** — which is
every record written before the field existed, and means today's bytes exactly.
`payment_token` additionally rides the x402 metadata (`x402.payment.status` /
`.payload`, the decoded token) **and** the deprecated `payment-signature` header
on the **same** request: a fallback that waited for a 402 would be an automatic
retry. An opaque (non-base64-JSON) token degrades to header-only rather than
announcing undecodable bytes in-band. No new table, no migration, no Alembic
revision — the kind is a label inside the existing envelope.

- **A label on the existing slot, not a fourth write path.** Omitted with a new
  credential the kind is **inferred** from the value (an x402 payload →
  `payment_token`, anything else → `api_key`, fail-safe in that direction);
  explicit wins; sent alone it **re-labels** the stored secret, so an operator who
  pasted a token before the field existed need not re-type it; `clear_credentials`
  drops the label with the value. A kind with no credential under it, and a kind
  together with `clear_credentials`, are both refused with a named 422 that never
  echoes the credential — either would report `credential_kind: payment_token`
  for an endpoint that sends no payment at all, to exactly the person who has just
  been handed a 402.
- **One predicate, both sides.** The store infers with the same function the
  client sends on (`a2a_protocol.decode_payment_token`). Two spellings would
  produce a credential the store labels `payment_token` while the transport
  declines to send it as one — a disagreement that reads as a platform bug rather
  than as the remote's refusal.
- **Honest status about a single-use token.** An x402 v3 token authorises ONE
  settlement, so a `payload.authorization.nonce` is flagged
  `credential_single_use` (on the record, the PUT response and the MCP
  registration) rather than refused — a provider that issues only single-use
  tokens must stay usable. The flag describes the stored value and cannot outlive
  it.
- **Reads show the label, never the value.** `GET /api/settings/a2a-endpoints`
  and `list_a2a_endpoints` report `credential_kind` only where a credential
  exists; the audit row records the label the store actually wrote (not the one
  the request sent, which may have been omitted).
- **Protocol-name evidence**: the x402 v2 names in use (`payment-signature` in,
  base64 `payment-required` on 402, `x402Version: 2`) and the A2A metadata keys
  were verified against the live provider SDK in trinity-enterprise#763; the
  outbound path imports no payments SDK, the token codec being a stdlib
  base64/JSON mirror. The x402 extension's **activation handshake is out of
  scope** — only the metadata carriage is adopted.

- **Flow**: `docs/memory/feature-flows/a2a-outbound-call.md`

### 32.6 A2A Inbound Payment Gate — x402 on `POST /a2a/{name}` (ent#679)
- **Status**: 🚧 In Progress
- **Implements**: trinity-enterprise#679 (epic trinity-enterprise#156); stacks on
  abilityai/trinity#3185 (the outbound consumer's 402 handling)
- **Description**: §32.2 authenticated the inbound door with a Trinity MCP key
  and nothing else, so a stranger — including a remote Trinity holding a valid
  x402 payment token — got **401** and could never reach a 402, never pay, and
  never be served. Meanwhile the paywall (`public-access.md` §23) lived only on
  the bespoke `POST /api/paid/{name}/chat` door, and the card said nothing about
  price. This puts the same paywall on the A2A door, in the A2A x402 message
  vocabulary, and states the price on the card.
- **FR-1 — One branch, decided by the principal**: the door resolves an
  *optional* principal (`dependencies.get_user_or_anonymous`). A resolved
  principal takes **today's path, unchanged**: the §32.2 gates, no payment, no
  facilitator call, no payment-log row. Only an *anonymous* caller can reach the
  payment path, and only for an agent that is BOTH A2A-exposed and
  Nevermined-enabled; anything else answers today's 401 bytes. Internal fleet
  traffic, owner/shared callers and subscription tenants are therefore
  unaffected by construction, not by a carve-out.
- **FR-2 — A refused credential is never downgraded into a payer**: the optional
  dependency degrades to anonymous on a **401 only**. A **403** (the connector
  and ephemeral-key fences) is re-raised. A credential Trinity recognised and
  then fenced must not be able to buy the access it was just refused.
- **FR-3 — "Takes payment" ≠ "can process one"**: the two facts get different
  honest answers. No price configured ⇒ 401 (the stranger has no business
  here). Priced but the payment SDK is absent ⇒ **501** (the door exists and is
  broken). Fusing them would answer "authenticate" to a caller holding a valid
  token for an agent whose card advertises a price — telling it to present a
  credential that does not exist.
- **FR-4 — 402 parity with the paid door**: a missing or unusable token answers
  **HTTP 402** with the paid door's body (`detail`, `payment_required`,
  `credits_per_request`) and base64 `payment-required` header, from the **one**
  requirements builder both doors share — a 402 built differently from the later
  verify is a rejection the caller cannot act on. `resource.url` names **this**
  door (`/a2a/{name}`), not the paid one: an x402 token signs the resource URL,
  so a token minted against the paid chat door cannot authorize an A2A call, and
  its **origin** is the shared public origin (`utils/public_url.py`), not
  `request.base_url` (#3215). `accepts[0].scheme` is the plan's own scheme, so a
  card (fiat) plan is payable here too. A rejected token answers **403** with a
  `reject` log row.
- **FR-4a — The reply Task carries the receipt where a client looks (#3215)**:
  the x402 metadata's primary location is **`status.message.metadata`** — the
  spec location, which the provider SDK's own `X402A2AUtils` reads — and it is
  **mirrored** onto the Task's top-level `metadata` from the same assignment (the
  same dict object, so the two cannot drift). Without the mirror a strictly typed
  client renders a settled, charged turn as `metadata: null`. A **free** turn
  emits no `metadata` key at all, so unpaid Task bytes and the idempotency
  snapshots built from them are unchanged.
- **FR-5 — Metadata-first token carriage**: the token is read from the A2A
  message metadata (`x402.payment.payload`) first and from the deprecated
  `payment-signature` header only as a fallback, matching the provider SDK's own
  precedence. When both are present the metadata wins, so a client migrating
  between rails cannot have a stale header silently decide what it pays with.
  Every malformed payload shape falls through to the 402 rather than raising —
  all of it is caller-controlled input on a route reachable with no credential.
  **No extension activation handshake** is implemented or advertised (§32.5's
  standing scope line): Trinity speaks the vocabulary, it does not negotiate.
- **FR-6 — One home for the money logic**: the settle/replay/honest-status
  branches (`public-access.md` §23.3, #1018) are **not** duplicated. Both doors
  call one orchestrator (`services/paid_turn_service.py`) that takes its
  collaborators as parameters, so a delivered-but-unsettled turn is
  `success_unsettled` on both rails, the dedup unit is the same
  `(token ∥ message)` one, and a replayed unsettled snapshot re-settles and
  converges identically. The paid door's behaviour is unchanged.
- **FR-7 — The card states the price (AC2)**: a priced agent's card declares a
  payment extension carrying `agentId`, `planId`, `credits`, `paymentType` and a
  `paymentInfoUrl` pointing at the public `GET /api/paid/{name}/info` document,
  so an x402-speaking client mints a token from the card alone and meets the
  paywall on its **first** request. Both card surfaces carry it (§32.4 FR-3's
  single producer). An unpriced or disabled agent's card is **byte-identical**
  to before. An unreadable payment config fails open (card served, no price
  block) — a card route has never 5xx'd, and the gate re-reads the config and
  still answers 402.
- **FR-8 — Attribution with no schema change**: a settled call is attributable
  from rows that already exist — the payer wallet on the `settle` log row, the
  execution row (`triggered_by="a2a"` + its principal fields), and the platform
  audit row (source IP + payer). No new column, no migration.
- **FR-9 — The paying path is rate limited before it costs anything**: per-IP
  **and** per-agent budgets are enforced ahead of any DB read or facilitator
  call. A distributed flood passes every per-IP bucket while still pinning one
  agent's facilitator quota, which only the per-agent limit sees.
- **FR-10 — A payer can retrieve what it paid for**: `tasks/get` and
  `tasks/cancel` are allowed to a payer whose token verifies **and** whose
  wallet matches that execution's payment-log rows. Every mismatch — including
  payer A polling payer B's existing task — answers byte-identical "task not
  found", so the binding is not an existence oracle.
- **FR-10a — The payer is bound before a `working` answer (#3749)**: on the
  paid door the row is minted inside `execute()`, after verify, dedup and the
  allow-list, so no unverified caller leaves a running row. When the turn
  outlives the §32.2 FR-8 budget, a `verify` row carrying the execution id is
  written for the admitted payer **before** the `working` answer, so FR-10's
  binding holds mid-turn. The charge still settles only at a successful
  terminal. A paid re-send while the turn runs keeps the `in_flight` refusal
  (the payer polls the id it holds). A payer `tasks/cancel` mid-turn is never
  settled and delivers no answer.
- **FR-11 — A duration plan is configurable honestly**: `credits_per_request`
  accepts **0**. A Nevermined *duration* plan charges by time — Trinity sends no
  amount to the facilitator and the plan defines the burn — so the old `>= 1`
  floor forced an operator to claim a per-call price nothing would ever charge.
  A negative amount is still a named 422. Such a plan's card declares
  `paymentType: "dynamic"`, not the contradictory `fixed`/0 that reads as free.
- **FR-12 — Open-core (mechanism in OSS)**: nothing here is edition-aware, the
  same shape §23.3's paid door has always had. The path is reachable only when
  the §32.2 exposure flag (settable only by the entitled provider) **and** the
  OSS Nevermined config are both on, and the enterprise inbound allow-list is
  consulted after verify as `x402:{payer}` — **fail-closed** on this path, the
  opposite bias to §32.2's authenticated callers, because here the payment is
  the authorization. **In an OSS-only build a configured price block on a card
  points at a door that answers 404**, because exposure is off: the card says
  what the agent costs, not that the door is open.
- **Flow**: `docs/memory/feature-flows/a2a-inbound-server.md`,
  `docs/memory/feature-flows/nevermined-payments.md`

---

### 32.7 A2A Outbound Endpoint Allowlist (trinity-enterprise#838, outbound-only since trinity-enterprise#885)
- **Status**: ✅ Implemented — outbound allowlist only; the rc-era inbound
  keyless door and internal-only scope were removed by trinity-enterprise#885
- **Implements**: trinity-enterprise#838 (parent trinity-enterprise#421),
  narrowed to outbound only by trinity-enterprise#885. Builds on #736/#761
  (outbound) and ent#157 (inbound).
- **Problem**: instances on one private network (a tailnet, a VPN) could not
  call each other's agents: outbound refused private/CGNAT addresses and
  `http://`, so two instances hardened to serve plain HTTP over a tailnet had
  no address to call each other on.
- **Allowlist** (OSS-core, admin and human only):
  `GET/PUT /api/settings/a2a-trusted-networks` (setting key
  `a2a_trusted_networks`; the name predates the narrowing and is kept).
  Entries are CIDRs, exact host names or `*.domain`. Refused by name: a CIDR
  overlapping the platform's own Docker networks (agents and the public tunnel
  reach the backend from there), loopback, link-local (cloud metadata),
  reserved and multicast ranges, anything broader than /8 (IPv4) or /32
  (IPv6), a one-label wildcard. The generic `PUT /api/settings/{key}` refuses
  the key.
- **Outbound**: an endpoint is allowed when its host matches a name entry or
  every address it resolves to is public or inside a CIDR entry. When CIDR
  entries exist, every non-public address must be inside one — an allowed name
  that resolves outside them is refused. An allowed endpoint may be
  private/CGNAT and `http://`; metadata, loopback and the platform networks are
  refused whatever the entries say. Checked when the endpoint is registered and
  again on every call, pinned as before. Every other endpoint keeps the
  public-HTTPS rule (`endpoint_private_address` / `endpoint_not_https`).
- **Inbound: nothing reads the list.** Every inbound A2A call needs a Trinity
  credential or an x402 payment, whatever network it arrives from: a caller
  with no credential gets the 401 an unexposed agent gives. The keyless
  trusted-network door, the internal-only scope and the inbound source
  resolution #3361 shipped in rc1–rc3 were removed before 1.0 (ent#885,
  operator ruling 2026-10-10 on ent#862). The columns
  `agent_ownership.a2a_scope`, `agent_ownership.a2a_keyless_internal` and
  `schedule_executions.source_host` stay in the DDL, unread and unwritten,
  until a post-1.0 drop under #746; an rc-era row with `a2a_scope='internal'`
  now behaves as an ordinary exposed agent (card served, keyed calls run).
- **Card discovery**: outbound discovery tries the registered endpoint's own
  card before the origin's (§32.5), without which one Trinity could not
  discover another's per-agent card.
- **Unchanged**: key-authenticated calls and the x402 gate (#679).
- **Tests**: `tests/unit/test_ent838_a2a_trusted_networks.py` (admin list +
  outbound), `tests/unit/test_ent885_outbound_allowlist.py` (on the list →
  admitted at register and call time; off it → the v0.9.5 refusal),
  `tests/unit/test_ent885_keyless_refused.py` (no credential → 401, no
  dispatch, from any network).
- **Flow**: `docs/memory/feature-flows/a2a-inbound-server.md` → Outbound endpoint allowlist

### 32.8 AAuth Agent Identity on the A2A Seam — prototype (ent#623)
- **Status**: ✅ Flows 1–4 graduated for Trinity-to-Trinity calls behind
  `aauth_enabled` (OFF by default; Settings → Integrations) — ent#862 PR1 (flag
  split, Settings surface, outbound endpoint UI). The core inbound allow-list and
  the execution-record attribution follow in ent#862 PR2/PR3.
- **Implements**: trinity-enterprise#623 (evaluation home: ent#558)
- **Description**: A Trinity agent calls an agent on a *different* Trinity
  instance and is authenticated as **itself** under AAuth's
  agent-identity-only mode, with no bearer secret of either instance configured
  on the other. Each instance is its own Agent Provider (self-hosted
  bootstrap): it publishes `/.well-known/aauth-agent.json` + a JWKS and
  self-issues `aa-agent+jwt` agent tokens; requests are signed per RFC 9421
  with the key conveyed by `Signature-Key: sig=jwt;jwt="…"`.
- **FR-1 — Switches + issuer (ent#862 N3)**: `aauth_enabled` (`system_settings`
  → `AAUTH_ENABLED` → OFF) governs Flows 1–4 and is the single input of
  `config.active_issuer()`; `aauth_prototype_enabled` (`AAUTH_PROTOTYPE_ENABLED`
  → OFF) is narrowed to the §32.9/§32.10 prototypes, which need BOTH
  (`config.prototype_active_issuer()`, read only at `aauth_person.require_live`).
  `aauth_issuer` (`system_settings` → `AAUTH_ISSUER`; `https://<host>`, no
  port/path, lowercase, never repaired). Switch OFF, or no valid issuer, leaves
  inbound, outbound and the card byte-identical to §32.2 / §32.5 — "on, inactive"
  is reported as such, never as live. **Settings surface**: `GET/PUT
  /api/settings/aauth` — admin on read; admin **and interactive** (`require_interactive`,
  no MCP key of any scope) on write; the body carries only the fields changed;
  an invalid issuer is `422 {reason: invalid_issuer}`; audited as
  `aauth_config_change`; the route also carries the §32.9 person server and
  the §32.10 resource allow-list (validated, empty clears), and the generic
  `PUT/DELETE /api/settings/{key}` refuses all five `aauth_*` keys
  (`cso-diff-2026-10-13-ent862` F1). `GET /api/settings/feature-flags` reports `aauth_available`
  (switch on AND valid issuer). Every backend compose file forwards
  `AAUTH_ENABLED=${AAUTH_ENABLED:-}` (empty default, so the row stays the
  observable source) — `tests/unit/test_ent862_aauth_settings.py`.
- **FR-2 — Identity**: `aauth:<agent-name>@<issuer-host>` — per agent, never
  per owner; no owner role travels with it. One instance signing key
  (Ed25519, AES-256-GCM at rest in `system_settings`, Invariant #12); each
  agent token binds a short-lived per-agent key via `cnf.jwk`.
- **FR-3 — Inbound verification (B)** runs before the body is parsed as
  JSON-RPC, only when the request carries `Signature-Key`: header/param shape →
  token claims → exposure + trusted-issuer pre-gate (the issuer host must
  appear in an `aauth:` allow-list entry for this agent, so B never fetches
  metadata for a domain an operator did not list) → metadata + JWKS (pinned
  public-HTTPS egress, 8 s deadline, same-origin `jwks_uri`) → token signature
  → HTTP signature (POST also covers `content-digest` + `content-type`) →
  digest over the body → replay (Redis, fail-closed). Failures are `401` +
  `Signature-Error` + RFC 9457 problem details.
- **FR-4 — Allow-list is strict for AAuth**: an AAuth caller must be listed by
  exact identity; an empty list, a missing provider or a provider error all
  refuse (fail-closed — the inverse of §32.2 FR-7's bearer gate). `aauth:`
  entries never count toward the bearer gate, so adding an AAuth peer cannot
  lock out bearer callers. Verified-but-unlisted → `403`.
- **FR-5 — Dual acceptance**: the bearer path is untouched on the same
  endpoint while the flag is on; the served card declares an `aauth` scheme
  **after** `bearerAuth`.
- **FR-6 — Attribution**: the caller identity, verification result and
  allow-list decision land on the callee's audit row (actor type
  `external_agent`) and on an `agent_activities` row. `tasks/get` /
  `tasks/cancel` answer an AAuth caller only for tasks that identity started;
  `message/stream` is refused for AAuth callers.
- **FR-7 — Outbound (A)**: an operator-registered endpoint may be marked
  `auth_scheme: aauth` (no credential; switching to it clears one; non-default
  ports refused). Only the agent's **own** key may place such a call — a human
  principal cannot make the backend sign as an agent. The request is signed
  over the final bytes sent. For a path-bearing `aauth` endpoint the card is
  read from `<endpoint>/.well-known/agent-card.json` first.
- **FR-8 — Outbound endpoint UI (ent#862)**: Settings → Integrations carries
  the OSS registry (`GET/PUT/DELETE /api/settings/a2a-endpoints`): list,
  register/update by name with `auth_scheme` (bearer | aauth — the aauth choice
  hides the credential field and says a stored one is dropped), remove (asks
  first), and the outbound kill switch; `register_a2a_endpoint` over MCP takes
  the same `auth_scheme`. The AAuth panel shows a federation-readiness checklist
  (issuer valid · switched on · outbound allowed · an aauth endpoint registered),
  each unmet item naming its next step.
- **Out of scope**: Person Server, missions, budgets, sub-agents, key
  rotation, hardware-backed keys. Stated limits: software key in the
  backend; identity keyed by agent name (a recreated name inherits it); the
  backend signs on the agent's behalf; inbound AAuth is inert without the
  private allow-list module.

### 32.9 AAuth Person Token — binding an agent to its owner (ent#878)
- **Status**: 🧪 Prototype on the §32.8 stack, behind BOTH `aauth_enabled` and `aauth_prototype_enabled` (ent#862), OFF by default — not a
  platform promise. Chained after §32.8; the resource/auth-token leg (ent#879,
  `call_aauth_resource`) is §32.10.
- **Implements**: trinity-enterprise#878 (evaluation home: ent#558)
- **Description**: An agent obtains a **person token** (`aa-person+jwt`) for
  one resource from its owner's **person server** (PS), as itself (the §32.8
  signature profile), after its owner has bound it once through the PS's
  link-and-code flow. The platform signs, holds and refreshes the token; the
  agent sees its metadata (`jti/aud/sub/exp`) and, while a binding is pending,
  the link + code it must relay to its owner. Nothing the agent sees is a
  credential. Flow: `feature-flows/a2a-aauth-agent-identity.md` Flow 5.
- **FR-1 — Person server setting + discovery**: `aauth_person_server`
  (`system_settings` → `AAUTH_PERSON_SERVER`; `https://<host>`, the issuer's
  strict server-identifier rule, never repaired). Unset → every request
  refuses `person_server_unconfigured` (409). `{ps}/.well-known/aauth-person.json`
  must carry `issuer` (= the configured PS), `jwks_uri`, `auth_token_endpoint`,
  `person_token_endpoint`; the two token endpoints must be on the PS's own
  origin (the only URLs a SIGNED request goes to on the PS's say-so);
  `jwks_uri` MAY be off-host. Pinned egress, 64 KB cap, 8 s deadline, 5 min
  positive / 60 s negative cache per worker.
- **FR-2 — Request as the agent**: a signed
  `POST {person_token_endpoint} {"resource", "capabilities": ["interaction"]}`
  with `Prefer: wait=N` (POST 5 s, resume 15 s, cap 15, total deadline
  wait + 8 — under the MCP gateway ceiling). The agent token is refreshed
  BEFORE the PS request so ≥ 20 min remain. `resource` must be an https server
  identifier (`invalid_resource` → 422). The PS leg uses its own capped egress
  (`services/aauth/egress.py`) that returns every status with headers, under
  the `a2a_client` guards (pinned address, no redirects, identity encoding,
  wire-size cap, token scrubbed from transport errors).
- **FR-3 — One key per chain**: the per-agent signing key is HKDF-SHA256-derived
  from the instance seed (`info = "aauth-agent-key|<issuer>|<agent>|<hour
  window>"`), so every worker holds the same key inside a window and a person
  token obtained on one worker (`cnf.jwk` names that key) is presentable on
  the other. A caller asks for `min_remaining` seconds of key life and gets a
  key whose window — cached or freshly minted — still has that long left, so a
  whole challenge chain (person token → resource token → auth token → call)
  finishes on one key. `signer.current_agent_key()` exposes key + RFC 7638
  thumbprint for ent#879's `presented_token` signing.
- **FR-4 — Holding and refresh**: the token lives in **worker memory** keyed by
  `(our issuer, PS, agent, resource)` and stamped with the key thumbprint it
  was bound to; `held_token()` serves it while ≥ 5 min remain, the PS is
  unchanged and the thumbprint is still the agent's current key. A token is
  accepted only as a `aa-person+jwt` JWS whose `iss` is the PS, `aud` the
  resource, `cnf` our key, `exp` ≤ 1 h (clamped by `expires_in` and the agent
  token's own `exp`); else `token_invalid`. The PS's signature over it is not
  verified here (the resource verifies it).
- **FR-5 — Pending interaction (Redis)**: a 202 with `AAuth-Requirement:
  requirement=interaction; url=…; code=…` + `Location` + `Retry-After` becomes
  a record under a 192-bit random `pending_handle` (`aauth:pt:handle:{sha256}`,
  pointer `aauth:pt:pending:{sha256(scope)}`, a per-agent set; TTL 30 min;
  max 3 open per agent → `too_many_pending`). Every PS-chosen string is
  validated before it is fetched, relayed or stored: the interaction url on the
  PS's origin, the code Crockford base32 (4–32 symbols), `Location` resolved
  relative and same-origin, `Retry-After` clamped 1–60 s. A second call before
  `next_poll_at` answers the same handle with no network call. `resume(handle)`
  is a signed GET of the pending URL driving the draft's state machine: 202
  continue · 200 issued · 403 denied/abandoned/revoked · 408 expired · 410 gone
  · 429 slow down (+5 s step, record kept) · an empty 404 `poll_rejected`
  (record kept — never delete a live binding on an ambiguous status). A record
  that cannot be persisted is `state_unavailable` (503), never an in-memory
  fallback; an un-persisted refresh answers `slow_down` so the client backs off
  anyway. A handle belonging to another agent, PS or issuer answers the uniform
  `pending_unknown`. A 200 on resume whose `cnf` is no longer our key (window
  edge) discards the record and re-requests — a bound agent gets a direct 200
  — reported as `reissued_for_key`.
- **FR-6 — Route**: `POST /api/agents/{name}/aauth/person-token`
  (`AuthorizedAgentByName`; the flag gate is a `Depends`, so with the prototype
  inert even a malformed body answers the uniform 404; then the agent's OWN key
  only — a human, a sibling agent or a `system` key gets 403 `aauth_agent_only`,
  the §32.8 FR-7 rule, stricter than `a2a.py`'s attribution-only self-check).
  Body `{resource, pending_handle?, wait?, execution_id?, trigger_source?}`;
  `PersonTokenResponse` has NO field that can carry the token (pinned). Budgets:
  10 new requests / min / agent, 30 polls / min / agent, 120 / min fleet-wide.
  Audit (`CREDENTIALS`) on state change only —
  `aauth_person_token_{issued,pending,denied,refused}` with `token_jti`, the key
  thumbprint, the outcome, a bounded `ps_error`, `execution_id` +
  `trigger_source` — never the token, handle, url or code.
- **FR-7 — MCP tool `request_person_token(resource, pending_handle?)`**
  (`tools/aauth.ts`, `operatorOnly`): self-acting — the agent comes from the key,
  agent scope only (`system` refused too; the backend wants the agent's own
  key). Returns `{success, outcome, jti, aud, sub, exp, cached,
  interaction?{url, code, link, pending_handle, retry_after}, next_step}` and
  never the token. **Advertised but inert when the flag is off**: the tool is
  always registered and the backend 404 becomes `{success: false,
  aauth_disabled: true}` (the `call_a2a_agent` precedent); dynamic registration
  through the #846 reconciler is registered debt. The description names the
  actor: relay the link only to your OWNER, privately (through `ask_operator`
  when no person is in the conversation) — whoever approves first becomes the
  person the agent acts for.
- **FR-8 — Live proof**: `scripts/dev/aauth_prototype/bind.sh <agent>
  <resource>` binds against the real PS with the agent's own key, prints link +
  code, polls honouring `retry_after`, exits 0 on `issued` printing
  `jti/aud/sub/exp`; `demo.sh up`/`wire` sets `aauth_person_server`. Do not
  `rewire` after binding — a new issuer host is a new agent to the PS.
- **Out of scope**: resource tokens / auth tokens / presenting the token to a
  resource (ent#879); RS256/ES256 verification of PS-issued tokens (#558 task
  G); owner-only delivery of the binding link (registered debt); dynamic MCP
  tool registration; missions, budgets, sub-agents, UI. **Stated limits**: the
  binding is to whoever approves first — the link is relayed by the agent in
  whatever channel it is in (the tool says owner-only, privately; the audit row
  records execution + trigger source); the instance key signs for every agent,
  so the PS binds the **instance's** name for the agent and a new issuer host
  is a new agent to it; the held token is per worker (a second worker
  re-requests — a bound agent gets a direct 200, no second consent); the tool
  is advertised but inert while the flag is off.

### 32.10 AAuth Resource Call — `call_aauth_resource` (ent#879)
- **Status**: 🧪 Prototype on the §32.9 stack, behind BOTH switches like §32.9 (ent#862), OFF by default — not a
  platform promise. Chained after §32.9 (the person token is one rung of this
  ladder).
- **Implements**: trinity-enterprise#879 (evaluation home: ent#558)
- **Description**: An agent calls an **allow-listed AAuth resource**
  (`{resource}{path}`, e.g. the Senzing sanctions API) AS itself, and the
  platform climbs the draft's requirement ladder for it — agent token →
  person token (§32.9) → **auth token** minted by the person server against
  a **resource token** the resource issued — holds every token, presents the
  right one, and relays the outcome: the resource's answer with its
  `AAuth-Budget`, or the link + code the owner must consent at, or a named
  refusal. Nothing the agent sees is a credential. Flow:
  `feature-flows/a2a-aauth-agent-identity.md` Flow 6.
- **FR-1 — Allow-list (the sink)**: `aauth_resource_allowlist`
  (`system_settings` → `AAUTH_RESOURCE_ALLOWLIST`; a JSON list or a
  comma-separated string of `https://<host>` identifiers under the issuer's
  strict rule). A call is allowed iff the named resource **equals** a listed
  identifier (origin equality, never a prefix); the path is judged separately.
  Fail closed every way: unset, empty, unreadable, malformed, a non-list or ANY
  invalid entry → the list is EMPTY, not partially honoured → every call
  refuses `resource_not_allowed` (403). Grant half: the admin settings
  catch-all (`require_admin`, never agent-callable); a Settings-UI row is
  registered debt.
- **FR-2 — Resource metadata + path**: `{resource}/.well-known/aauth-resource.json`
  must carry `issuer` (= the resource) and a same-origin `jwks_uri`; the
  declared `authorization_endpoint` / `revocation_endpoint` / `usage_endpoint`
  must be same-origin and are **never callable through this route** (a `path`
  equal to one of them, `/.well-known/…`, `..`, `//`, a query, a fragment or a
  `%`-escape is `invalid_path` — the path is signed byte-for-byte as sent).
  `access_mode` decides the starting rung (`auth-token` / `person-token` start
  at the person token); `additional_signature_components` are honoured for
  `content-type` / `content-digest` only, anything else refuses
  `unsupported_signature_components`. Cached per `(issuer, document)` like
  the agent documents; 60 s negative cache.
- **FR-3 — The ladder** (`services/aauth/resource_client.py`, FastAPI-free):
  present the best held token (auth > person > agent) in `Signature-Key` while
  the **agent key always signs** (`AAuth-Capabilities: interaction` on every
  resource send); 2xx → `result`; 401 `requirement=agent-token` → once more
  with the agent token; 401 `requirement=person-token` → §32.9's
  `person_token` → retry once; 401 `requirement=auth-token; resource-token=…`
  → **verify the resource token** (FR-4) → exchange at the PS (FR-5) → retry
  once (a step-up while presenting an auth token: once); 401
  `Signature-Error: expired_jwt|revoked_jwt` on an auth token → evict, fall to
  the person token, ONE re-authorization; PS `expired_presented_token` /
  `invalid_presented_token` → forget the person token, ONE fresh chain; 402 →
  `payment_required` (surfaced, never retried); 403 → `denied`; 408 →
  `expired`; 410 → `gone`; 429 → `rate_limited` + `retry_after`; 202 from the
  resource (same-origin `Location`) → `pending` — **never polled inline**;
  an unknown or malformed requirement → `unsupported_requirement:<value>`,
  never a blind retry; an auth-token challenge while presenting the AGENT
  token → `unexpected_challenge` (the agent token is never a
  `presented_token`). Bounds derived from the longest legal chain: ≤ 6
  resource sends, ≤ 3 PS exchanges, one 25 s budget (under the MCP gateway),
  per-leg timeout `min(10 s, remaining)`; a timeout after a POST was sent
  carries `possibly_executed: true` (#914). Every token the call held — plus
  the generic compact-JWS shape — is scrubbed from any body or error text
  before it reaches the agent; the body is capped and sanitised like #736.
- **FR-4 — Resource-token verification (security sink)**: before the PS is
  contacted, the `aa-resource+jwt` must verify under the resource's JWKS
  (`kid` resolves, Ed25519 signature, no forbidden header params) and bind to
  THIS exchange: `iss` = the resource, `dwk` = `aauth-resource.json`, `aud` =
  our PS (**three-party**) or a **discoverable access server** (**four-party**,
  ent#928: a strict `https://host` identifier whose
  `/.well-known/aauth-access.json` is fetchable through the pinned public-URL
  egress and names itself as `issuer`, checked only AFTER the signature
  verifies; any other `aud` — no document, issuer mismatch, private or
  non-https address, port, path, malformed — is refused
  `resource_token_invalid:aud` with no PS call), `agent_jkt` = the agent's
  current key thumbprint, `ps` = our PS, `sub` + `presented_jti` = the token
  we just presented, `exp` in the future, `iat` not in the future, lifetime
  ≤ 1 h (WARN above 5 min). One red test per check; a failure is a named
  refusal and a WARN "possible tampering", never a PS trip. The verified
  token carries its mode (`as_url`: the AS, or none).
- **FR-5 — Auth-token exchange + cache (Redis)**: a signed
  `POST {auth_token_endpoint}` `{resource_token, presented_token, justification,
  capabilities: ["interaction"]}` with `Prefer: wait=10` — in BOTH modes to
  OUR person server; in four-party the PS federates with the access server
  the resource token named, the agent never calls the AS (ent#928). 200 →
  the `aa-auth+jwt` is **inspected, not signature-verified** (`typ`; `iss` =
  the resource token's `aud` — the PS with `dwk` `aauth-person.json` in
  three-party, the AS with `dwk` `aauth-access.json` in four-party, a token
  from the other kind of server refused; `ps` = our PS in both; `aud` = the
  resource, `cnf` = the agent's key, `sub` = the presented token's, `exp` ≤
  the presented token's), held under its real issuer, and cached under
  `aauth:at:{sha256(issuer|ps|agent|key_thumbprint|resource|scope)}` with TTL
  `exp − 300` — a second call reuses it with **zero PS trips** (the AC); a
  cache that cannot be read is "not held", never an unsigned call. 202
  `requirement=interaction` → `interaction_required` (link + code + handle);
  202 `requirement=approval` → `pending`; 400 token-endpoint codes → named
  refusals; 403 `user_unreachable` → `denied`; 502 `as_unreachable` →
  `ps_unreachable`. Pending records live in §32.9's Redis handle namespace
  with kinds `ps_interaction` / `ps_approval` / `resource_polling`, carry the
  STORED request (method, path, body ≤ 64 KiB, key thumbprint, presented
  `jti`) and never a token; `resume(handle)` is one signed `GET` of the
  pending URL with `Prefer: wait=15` and, once the PS has minted the auth
  token, **re-sends the stored request** — what runs is what the person
  consented to, never caller-supplied arguments. A handle belonging to
  another agent, issuer or PS is the uniform `handle_unknown`; a key rotated
  since the consent is `key_rotated` (start over).
- **FR-6 — Route**: `POST /api/agents/{name}/aauth/resource-call`
  (`routers/aauth_resource.py`, `AuthorizedAgentByName`; §32.9's gates reused:
  the flag gate as a `Depends` → uniform 404 before body validation; then the
  agent's OWN key only → 403 `aauth_agent_only`, consulted BEFORE the
  allow-list so a refused principal learns nothing about it). Body is
  **discriminated**: a new call `{resource, method ∈ {GET, POST}, path, body
  (JSON object ≤ 64 KiB, serialised once and signed as sent), justification
  ≤ 500, dedup_label (REQUIRED), execution_id?, trigger_source?}` XOR a resume
  `{pending_handle, wait?}`; no request or response field can carry a token
  (`token_kind` is a three-word literal; pinned). Protocol outcomes are
  **200 with `outcome`** ∈ `result` (status, body, content_type, truncated,
  budget{cost, balance, unit}, token_kind, challenges, replayed) ·
  `interaction_required` / `pending` (`interaction{pending_handle,
  retry_after, requirement, at, url?, code?, link?, expires_at}`) · `denied` /
  `expired` (reason, do_not_retry) — each with a `next_step` naming the actor;
  refusals are HTTP errors `{reason, message, resource?, challenges?,
  retry_after?, possibly_executed?, budget?}`: 403 `resource_not_allowed`, 402
  `payment_required`, 409 `person_server_unconfigured` / `effect_in_progress`,
  422 `invalid_*` / `unsupported_signature_components` / `effect_unguarded`,
  429 `rate_limited`, 503 `state_unavailable`, 504 `timeout`, 502 otherwise.
  Budgets: 20 new calls / min / agent, 30 resumes / min / agent, 120 / min
  fleet-wide.
- **FR-7 — Effect guard + audit**: a new call runs under the #1084
  `effect_guard("aauth_resource", {resource, method, path}, dedup_label)` — the
  body is deliberately not identity; only `result` / `denied` complete the
  claim (a replay answers the stored snapshot with `replayed: true` and sends
  nothing), every other outcome releases it so the post-consent retry runs for
  real; a resume never enters the guard; an in-flight duplicate is 409. The
  24 h snapshot of a `result` (the sanitised answer — for Senzing, sanctions
  candidates) in `idempotency_keys` is the #736 precedent and is stated. Audit:
  `EXECUTION aauth_resource_call` once the ladder ran, `AUTHORIZATION
  aauth_resource_refused` for a pre-egress refusal; details carry the agent,
  resource, method, path, token kind, outcome, status, budget cost/balance,
  the ordered `challenges`, `pending`/`at`/`requirement`, `replayed`,
  `resumed`, `execution_id`, `trigger_source` — **never** a token, the body,
  the justification (INFO-logged through `sanitize_text`, not persisted), a
  handle, a url or a code. One `agent_activities` row per call (direction
  `aauth_resource`, host + outcome + token kind), fail-open.
- **FR-8 — MCP tool `call_aauth_resource(resource, method, path, body,
  justification, dedup_label | pending_handle)`** (`tools/aauth.ts`,
  `operatorOnly`, always registered — the §32.9 mechanism; backend 404 →
  `aauth_disabled`): self-acting, agent scope only; call XOR resume enforced in
  the schema; returns the backend union verbatim plus `agent`, strips any
  token-shaped field, and turns an HTTP refusal into `{outcome: refusal,
  refusal{reason, message, http_status, retry_after?, challenges?,
  possibly_executed?}, do_not_retry, next_step}` — `do_not_retry` is false
  only for `rate_limited` / `state_unavailable` / `ps_unreachable` /
  `effect_in_progress` / a plain timeout, and a `possibly_executed` timeout is
  final ("the resource may already have run and charged for the call — tell
  your owner"). Description < 2,048 chars, names the actor (relay the link
  only to your OWNER, privately; `ask_operator` when no person is present).
- **FR-9 — Live proof**: `demo.sh up`/`wire` sets `aauth_resource_allowlist`
  (Senzing + whoami) and `aauth_person_server`; `demo.sh run` step 7 binds
  (`bind.sh`, waits for the owner) and step 8 runs
  `scripts/dev/aauth_prototype/senzing_check.py` with the agent's own key
  against `POST /v1/search_entities` `{"FEATURES": [{"NAME_FULL": …},
  {"ADDR_COUNTRY": …}]}`, printing the identity used, the challenge sequence
  actually seen, the top candidates' `match_key` / `match_level`, the
  `AAuth-Budget` cost, then a second call that must show `challenges: []` and
  `token_kind: auth` (zero PS trips); then A's `aauth_resource_*` audit rows.
  `demo.sh rehearse` runs 1–8 with no pause (step 7 asserts the binding is
  present, step 8 prints a consent link instead of polling); `down` clears
  both settings keys. `senzing_check.py` works from a laptop with the agent's
  MCP key.
- **Out of scope**: verifying anything about a four-party access server beyond
  its published metadata (the PS does the federation; the agent never dials
  the AS — ent#928); the PS `interaction_endpoint` relay; pre-authorisation through the
  resource's `authorization_endpoint` (challenge-driven only, T8); signature
  components beyond `content-type` / `content-digest`; a relaxed (off-origin)
  resource `jwks_uri`; signature verification of the PS-issued auth token (T5,
  #558 task G); paying a 402; a Settings-UI row for the allow-list (registered
  debt); dynamic MCP tool registration. **Stated limits**: the allow-list is a
  settings key an operator edits by hand; auth tokens and pending records live
  in Redis under the transient-secret posture (Invariant #12 — proof-of-
  possession-bound, useless without the agent key, TTL-bounded); the PS's
  signature over the auth token is inspected, not verified (the resource
  verifies it); the effect guard arms only for a real execution of the agent
  (the MCP path) — a script run with `execution_id=manual` proceeds unguarded
  and says so, an unknown id is refused on a pull-pilot agent (#2392); the
  `result` snapshot persists the sanitised answer for 24 h; the binding-hijack
  limit of §32.9 applies to the consent link relayed here too.

## 45. Per-Agent MCP Exposure — Dedicated Dynamic Tools (#846)

**Description**: A per-agent owner-toggled flag (`mcp_exposed`, default off) that publishes
an agent as a first-class MCP tool. When enabled, the Trinity MCP server dynamically
registers a dedicated `chat_with_<slug>` tool — functionally identical to `chat_with_agent`
with the agent name pre-filled — so a curated, well-known agent surfaces as a named tool
instead of requiring `list_agents` + `chat_with_agent`. Toggling adds/removes the tool at
runtime with **no MCP-server restart**. The flag publishes a surface only; execution always
runs the same access gate, so ownership/sharing is never bypassed. Each dedicated tool's
description also carries the delegation contract verbatim (abilityai/trinity-enterprise#568,
[scheduling.md §37.5](scheduling.md#375-the-delegation-contract-taught-where-callers-read-abilityaitrinity-enterprise568)).

- **FR-1 — Toggle**: `agent_ownership.mcp_exposed INTEGER DEFAULT 0`; owner-only `GET`/`PUT
  /api/agents/{name}/mcp-exposed`. PUT refuses the system agent (403). Getter/setter both guard
  `deleted_at IS NULL` (a soft-deleted agent can never be flipped exposed). Dual-track migration
  (SQLite `agent_ownership_mcp_exposed` + Alembic `0009`).
- **FR-2 — Canonical slug (single backend source of truth)**: the backend computes the
  deterministic, collision-free `tool_name` over the full exposed set (sorted; sanitized
  `chat_with_<slug>`; `_<sha1(name)[:4]>` suffix on agent-vs-agent base-slug collision). The
  per-agent GET and the internal poll endpoint use the same helper, so UI and MCP never
  diverge.
- **FR-3 — Internal poll endpoint**: `GET /api/internal/mcp-exposed-agents` (`X-Internal-Secret`)
  returns `{agent_name, tool_name, description}` per exposed agent. `description` is generated
  from cheap Docker `trinity.template` label metadata (no container read; works for stopped
  agents).
- **FR-4 — Refresh = poll**: the MCP server polls the internal endpoint (~20s), diffs an
  `agentName→toolName` map, and calls FastMCP `addTool`/`removeTool`; FastMCP fans
  `notifications/tools/list_changed` to live sessions. The reconciler is **fail-open** (mutate
  only on a valid 200; keep last-known set otherwise) and holds an in-flight mutex. A final
  guard skips any `tool_name` colliding with a built-in tool.
- **FR-5 — No logic fork**: the `chat_with_agent` body is extracted into a shared
  `runAgentChat`, reused by `chat_with_agent` and every dedicated tool (preserves #946 pull
  routing, parallel/self-task paths, idempotency tokens, #914 gateway-timeout recovery, access
  denial). Dedicated tools register with the `connectorDenied` visibility gate and bind their
  audit target (no `agent_name` param).
- **FR-5a — Chain-depth refusal is a result, not an error (#2806)**: when the backend refuses a
  hop with 403 `detail.error == "inter_agent_depth_exceeded"` (`core-agent.md` §9.1.1),
  `client.chat` / `client.task` / `client.fanOut` return a typed refusal instead of throwing,
  and `runAgentChat` (sequential, parallel, self-task and pull-routed branches) and `fan_out`
  answer `{"status": "inter_agent_depth_exceeded", "agent", "depth", "max_depth",
  "retryable": false, "message"}` so the calling model reads "stop, do not retry or re-route".
  A 403 without that code (access denial, SELF-EXEC-001) still throws as before.
  Since #2973 `run_agent_loop`, `trigger_agent_schedule` and `emit_event` return the same
  refusal object (`client.ts::depthRefusalFromError`).
  Since #4357 the refusal also carries `exhausted_by` (the caller's own execution that set the
  depth, or `{"kind": "event_claim", "chain_depth"}`; `null` is passed through as `null` when the
  backend could not read it, and a non-object is dropped) and `resets` (what lowers the depth;
  `client.ts::DEPTH_RESETS` when the body has none). The fallback `message`, used only when the
  body carries none, keeps "Do not retry this call or route it through another agent" verbatim
  and ends with the reset sentence. No tool description mentions depth, so none changed.
- **FR-5b — `execution_id` parity (#3232)**: dedicated `chat_with_<slug>` tools declare and
  forward `execution_id` with `chat_with_agent`'s semantics, including the async report-back
  default and the `manual` opt-out ([public-access.md §15.1h](public-access.md), MCP caller
  contract). The parameter must be **declared**: the zod schema drops an undeclared key before
  `execute`, which is how the value used to vanish. Both tools publish the one
  `EXECUTION_ID_PARAM_DESCRIPTION`, and the reconciler takes a required `reportBackEnabled`
  so the `MCP_REPORT_BACK_ENABLED` kill switch reaches the dedicated tools too.
- **FR-6 — Surfacing**: `mcp_exposed` is exposed on `GET /api/agents` / MCP `list_agents`. A
  Settings-tab toggle ("Expose via MCP") shows the computed tool name and up-to-poll-interval
  latency copy.

**Deferred**: WS push (poll latency ≤20s is fine for an owner-toggled flag); a partial index on
`mcp_exposed`; tool-name stability across an agent rename (rename re-slugs); multi-replica MCP
servers (each replica polls + reconciles independently).

---

## Trinity Helper MCP Server (#1459)

**Description**: A standalone, dependency-light MCP server (`src/helper-mcp/`, npm
`trinity-docs-mcp`) that exposes the public Trinity Docs Q&A service
(DOCS-QA-001, `docs/memory/feature-flows/trinity-docs-qa.md`) as MCP tools, so anyone can
add a grounded "ask Trinity anything" assistant to Claude Code / Claude Desktop / any MCP
client **without running a Trinity instance**. Pure protocol adapter over the existing
`ask-trinity` Cloud Function — no new backend/QA logic, no authentication, no credentials.
Distinct from the main Trinity MCP server (`src/mcp-server/`, requires a Trinity API key).

- **FR-1 — `ask_trinity` tool**: `{question (required, ≤4,000 chars), session_id?
  (opaque string)}` → POSTs the public endpoint; returns the answer plus the response
  `session_id` for multi-turn follow-ups. Session expiry is **silent** server-side (an
  expired/invalid id yields a NEW session with HTTP 200/`SUCCEEDED`) — the tool always
  returns the effective session_id and appends a context-lost warning when it differs
  from the input.
- **FR-2 — `get_agent_requirements` tool**: fetches `docs/TRINITY_COMPATIBLE_AGENT_GUIDE.md`
  from raw.githubusercontent.com at call time (living doc, no bundling staleness); on fetch
  failure returns a static quick-reference fallback + the GitHub URL, never an error-only
  response. Same tool name/shape as the main MCP server's (per-server namespacing).
- **FR-3 — Robustness**: 50s abort timeout (under the 60s MCP client default), no
  auto-retry, `redirect: "error"`, non-JSON response guard, structured error text for
  non-200 / `state != SUCCEEDED` / empty answer — a tool call never crashes the server.
  `session_id` is an opaque string end-to-end (live values exceed 2^53; numeric handling
  would corrupt them).
- **FR-4 — Distribution**: npx-runnable stdio package; runtime deps = official
  `@modelcontextprotocol/sdk` + `zod` only (deliberately NOT fastmcp — smaller
  supply-chain surface); `console.error`-only logging (stdout is the JSON-RPC channel);
  Node ≥18 guarded at startup. Publish via `.github/workflows/publish-helper-mcp.yml`
  (npm provenance; one-time manual first publish creates the package, then trusted
  publishing takes over).
- **FR-5 — Endpoint override**: `ASK_TRINITY_ENDPOINT` env var (default: the public Cloud
  Function URL) for self-hosted mirrors and the CI smoke test; logged to stderr when set.
- **FR-6 — Corpus**: the docs-sync workflow indexes `docs/onboarding/**`,
  `docs/user-docs/**` (incl. the 264-Q&A FAQ) and `docs/TRINITY_COMPATIBLE_AGENT_GUIDE.md`
  so answers cover evaluator/operator questions, not just onboarding.

**Deferred**: hosted remote Streamable-HTTP endpoint + vanity URL + MCP registry listing
(fast-follow; the official SDK keeps the transport option open); Cloud Function citations
passthrough (the endpoint returns no citations today — the adapter forwards a `citations`
field if it ever appears); #1460 (`ask_trinity` inside the main Trinity MCP server —
shares the same tool name/schema and endpoint-client contract).

---

## Agent MCP Key — Detection, Self-Heal & Rotation (#1854)

- **Status**: ✅ Implemented
- **GitHub Issue**: #1854 (Parts 1 + the container-truth half of Part 2)
- **Area**: MCP key scope + per-agent credential lifecycle. The auth-fence primitive it
  adds (`reject_non_interactive_principal`) is cross-linked from
  [auth.md](auth.md) but owned here.

### Problem

Nothing validated that an agent container authenticates to the Trinity MCP server with
**its own** `scope='agent'` key. If the `trinity` entry in an agent's `.mcp.json` carries a
**user-scoped** key, the platform accepts it and the agent operates with the *owner's*
identity: `list_agents` returns the owner's whole accessible set and the `agent_permissions`
matrix is silently bypassed (both gates are `scope === "agent"`-conditional and live in the
MCP server). No surface showed which key an agent actually presents, and the platform had no
way to mint or rotate an agent-scoped key — the only recovery was hand-editing a protected
file inside the container.

The agent server re-injects the `trinity` entry from env on **every** start, but the
injection early-returns unless **both** `TRINITY_MCP_URL` **and** `TRINITY_MCP_API_KEY` are
present — and the creation-time mint is `try/except`-swallowed, so a failed mint drops both
and the self-heal never runs. Three live drift causes therefore exist: key absent from env,
container never restarted, and a *second* Trinity-pointing entry under a non-`trinity`
server name (which the injection never touches and which no credential rotation can fix).

### FR-1 — Detect: container config-truth probe

- `POST /api/agents/{name}/mcp-key/verify` asks the **running container** what it is
  configured with, rather than reporting what the platform believes.
- One `docker exec` (`execute_command_in_container`, the established primitive) runs a
  base64-injected Python script that reads `~/.mcp.json`, extracts each server entry's
  bearer token, and emits **only `sha256(token)`** — the token itself, and the file body,
  never cross the container boundary. Server names are truncated/sanitised.
- The digest is matched against `mcp_api_keys.key_hash` (plain unsalted SHA-256), yielding a
  per-entry verdict: `ok` · `foreign_user_key` ("this agent authenticates as user X — the
  permissions matrix is not in effect") · `foreign_agent_key` · `unknown_key` ·
  `not_configured` · `shadow_entry` (a second Trinity-pointing entry under a non-`trinity`
  name) · `unavailable` (stopped container / exec failure — degrade, never 500).
- Deliberately a separate explicit route, not folded into the GET: a `docker exec` per panel
  load would be slow. The panel calls it on mount when the agent is running.

### FR-2 — Self-heal: start-time drift predicate

- `check_agent_mcp_key_matches(container, agent_name)` joins the eight existing
  `check_*_matches` predicates in `start_agent_internal`. Drift when `TRINITY_MCP_API_KEY`
  **or** `TRINITY_MCP_URL` is absent from the container env, or when `sha256(env value)`
  matches no **active** `scope='agent'` row for the agent.
- On drift the recreate mints a fresh key and bakes **both** `TRINITY_MCP_API_KEY` and
  `TRINITY_MCP_URL` (plus `TRINITY_BACKEND_URL`) so the agent-server injection actually
  runs. A successful mint satisfies the predicate on the next evaluation, so the recreate
  converges in one pass; starts are manual, never timed, so a failed mint costs at most one
  extra recreate per start.
- `trinity-system` and ephemeral ghosts are **exempt** (the system key is `scope='system'` —
  minting an agent-scoped replacement is an irreversible privilege downgrade; ghosts are
  volume-less and "never recreate").
- The heal takes the **same** `agent:mcp_key_regen:{name}` lock as FR-3 and does **nothing**
  when it cannot hold it. It runs the identical capture→mint→DELETE sequence, and there is no
  per-agent start lock, so two concurrent starts both observe the drift; if the second
  captures after the first's mint but before its delete, it removes the key the first is
  about to bake in and the surviving container 401s all four readers. A mint taken outside
  the lock can still be captured-and-deleted by the holder, so the three steps are atomic as
  a unit. Failure is **silent and inert** here (nothing minted, nothing deleted, the recreate
  proceeds on the existing env, the next start retries) — the opposite of FR-3's loud
  503/409, because nobody asked for a heal.
- The heal writes an `agent_key_self_heal` audit row (metadata only, actor `system`): it
  mints and deletes credentials fleet-wide with no human in the loop, and an INFO log is not
  an audit trail for a feature premised on the platform not knowing what its agents
  authenticate with.
- The env plaintext is hashed and discarded — never logged.

### FR-3 — Rotate: owner-visible key + deliberate regeneration

- `GET /api/agents/{name}/mcp-key` → `{exists, key_id, key_prefix, scope, created_at,
  last_used_at, usage_count, health, health_detail}`. Never the secret.
- `POST /api/agents/{name}/mcp-key/regenerate` → mint → reconcile → deliver → delete
  superseded, in that order, returning **metadata only — no plaintext**. The agent-key
  plaintext has never been exposed over HTTP and nobody outside the container has any use
  for it; returning it would create a credential-exfiltration primitive on an
  owner-reachable route.
- Ordering and concurrency:
  1. refuse `trinity-system` / ephemeral ghosts (**409**), before any mutation;
  2. acquire `agent:mcp_key_regen:{name}` — **fail-CLOSED**: Redis unavailable ⇒ **503**
     (two interleaved rotations under a failed-open lock end at "container holds K1, the
     only active row is K2", permanently 401-ing the heartbeat, result callback, pull
     worker and MCP client, with the surviving plaintext unrecoverable);
  3. **capture** the active `scope='agent'` id set *before* the mint;
  4. mint (`is_active=1` set explicitly);
  5. reconcile `spawned_by_key_id` (FR-4) — before delivery;
  6. deliver — **running** agent: `clear_agent_breakers` then container recreate with an
     `env_overrides` payload carrying key + URL + backend URL; **stopped** agent: DB-only,
     no recreate (a recreate would silently start a deliberately-stopped, possibly
     quarantined agent — the drift predicate bakes the key on its next start);
  7. delete the **captured** superseded ids (not "everything except the new id" — there is
     no per-agent start lock, so a concurrent `recreate_missing_container` mint must not
     become collateral damage);
  8. audit; return metadata.
- Superseded keys are **DELETEd, not deactivated**: `recover_agent_ownership` reactivates
  every inactive per-agent row, so a deactivated rotated-out key would come back alive after
  a soft-delete/recover cycle — rotation would not be durable.
- Deletion is `scope='agent'`-only. The existing `deactivate_agent_mcp_keys` /
  `set_agent_keys_active` helpers span `('agent','connector')` and must **not** be reused —
  they would silently revoke the owner's MCP **connector** key.
- 409-adoption post-condition: `recreate_container_with_updated_config` can adopt a
  container someone else created on a name conflict. After the recreate the container is
  reloaded and its `TRINITY_MCP_API_KEY` compared **in full, constant-time** against the
  plaintext just minted; if it differs, **nothing is deleted** and the call fails. Not a
  `key_prefix` comparison — the prefix is `api_key[:20]` and its first 12 characters are the
  constant `trinity_mcp_`, so that would put an eight-character assertion between a
  stranger's container and the DELETE of every superseded key.
- Honest failure semantics: the old container is stopped and removed *before* the
  replacement is created, so a post-removal failure leaves the agent with no container. The
  response says exactly that ("the container was replaced and failed to start; press Start
  to rebuild") and claims no continuity; superseded keys are left in place so the drift
  predicate / `recreate_missing_container` heal on the next start.

### FR-4 — `spawned_by_key_id` reconcile (idempotent)

`enforce_agent_spawn_scope` 403s unless `get_agent_mcp_api_key(parent).id ==
child.spawned_by_key_id`, so rotation would silently and unrecoverably sever parenthood for
every child. `reconcile_spawn_key_id(agent, current_id)` re-points children with
`spawned_by_agent = :agent AND spawned_by_key_id IS NOT NULL AND spawned_by_key_id !=
:current_id`. Keyed on `!= current`, **not** `= old_id`: `get_agent_mcp_api_key` is
`ORDER BY created_at DESC LIMIT 1`, so an `= old_id` form is a no-op the instant the mint
commits, and children stranded by an earlier crashed rotation could never be repaired. Runs
*before* delivery — otherwise a 403 window spans the whole recreate and a crash mid-flight
makes it permanent. The gate itself is **not** relaxed (that would widen a security
boundary whose purpose is a precise single-identity match); the predicate is scoped to rows
whose provenance already names this parent, so it cannot grant parenthood over an agent this
parent never spawned.

### FR-5 — Auth

- Path auth is `OwnedAgentByName` (uniform 404, Invariant #8/#186 — no 404-then-403 split).
- **Allowlist, not denylist**: `User.mcp_scope` is populated for every MCP-key principal and
  `reject_non_interactive_principal` 403s whenever it is not `None`. A two-item denylist
  (`reject_agent_principal` + `_reject_connector_principal`) leaves `scope='system'` walking
  through both (`agent_name` and `connector_agent` are both `None` for it) — and
  `can_user_share_agent` returns `True` fleet-wide on an admin-owned install. `scope` is
  free-text with no CHECK constraint, so only an allowlist is fail-closed against a sixth
  scope.
- Rate-limited per agent and per actor (`services/rate_limiter.enforce`) — for an admin,
  ownership is fleet-wide, so an unthrottled loop is a scripted fleet-wide
  container-recreate storm.
- Audited (`AuditEventType.MCP_OPERATION`, success **and** failure) with
  `{new_key_id, new_key_prefix, superseded_key_ids, delivery, children_repointed}` plus the
  actor's `mcp_key_id`/`mcp_scope`. **Never** the plaintext, the key hash, `env_vars`, the
  probe output, or a raw exception string — `audit_log` is append-only with a 365-day
  no-delete trigger and an unsanitised `details` column, so anything written there is
  permanent.

### FR-6 — Health signal

| State | Predicate | Tone |
|---|---|---|
| `missing` | no active `scope='agent'` row | Warning |
| `env_absent` | the container env has no `TRINITY_MCP_API_KEY` / `TRINITY_MCP_URL` | Warning |
| `env_mismatch` | the env key matches no active `scope='agent'` row for this agent | Warning |
| `never_used` | row exists, `last_used_at IS NULL` | Neutral (Warning when corroborated) |
| `stale` | `last_used_at` materially older than the agent's most recent execution | Warning |
| `active` | recently used | Info |

The two `env_*` states **outrank** every usage-derived state: a key row that exists and was
used last week says nothing about what the container runs with *now*, and reporting `active`
over an env with no key at all is the green-during-the-incident failure this feature exists to
remove. They cost a Docker **inspect**, not the FR-1 docker **exec**, so the panel is honest on
load; the match verdict is delegated to `check_agent_mcp_key_matches` so the panel and the
start-time recreate decision cannot disagree; and any error falls back to the usage-derived
state rather than claiming unobserved drift.

`stale` is load-bearing: the motivating incident's signature is literally *"the agent-scoped
key sat unused for months"* — non-NULL but old — which a binary used/unused predicate renders
as green. `last_used_at` is a genuine signal because the high-frequency agent paths
(heartbeat, result callback, internal) deliberately pass `track_usage=False`, so the field
tracks real MCP tool use.

Wording is **discriminating, not quiet**: bare `never_used` with no corroboration renders
neutral (a legitimately non-collaborating agent must not be accused), but `never_used`/`stale`
**plus** executed turns **plus** a non-`ok` FR-1 verdict renders as a warning.
`trinity-system` is exempt from the health status entirely (its key is `scope='system'`, so
it would report a permanent false `missing` on the platform orchestrator).

### FR-7 — Adjacent principal guards (in blast radius)

`db.revoke_mcp_api_key` / `db.delete_mcp_api_key` skip the ownership check entirely for
admins, so on a default admin-owned install *any* agent-scoped key could delete **every** MCP
key in the instance — a one-request fleet-wide auth wipe. `POST /connector/key` likewise
returns a sibling's plaintext to an agent principal. All three now run
`reject_agent_principal` + `_reject_connector_principal`.

### Still exploitable after this change (stated plainly)

- An agent whose `.mcp.json` carries a user-scoped key still authenticates as the owner and
  still bypasses `agent_permissions`. This **detects and repairs**; it does not **prevent**.
- The foreign user key itself is not revoked by rotation — FR-1 surfaces *which* key row the
  container presents so the owner can revoke it in Settings → MCP Keys.
- A compromised agent presenting a sibling's key is still undetectable at request time
  (needs request-origin attribution, deferred).

### Deferred

- **Part 2b — request-origin attribution.** No reliable "this request came from agent
  container X" signal reaches the backend on the MCP path (the MCP server forwards no origin
  marker, and client IP cannot substitute: port 8080 is published on all interfaces and the
  frontend also lives on `trinity-agent-network`). Best candidate is the #1159 derived
  `X-Trinity-Agent-Token`. Explicitly **not** the "unpublished second listener" trick — that
  is a self-declared origin, bypassed by editing the same `.mcp.json` line above the header.
- **Part 3 — enforcement flag** (default OFF), strictly downstream of 2b. Must be an
  explicit **allowlist over all five scopes** (`user`, `agent`, `system`, `connector`,
  `portal_delegate`) — "reject non-agent" breaks the system agent, the connector and
  portal_delegate.
- **`.mcp.json` re-clobber by git sync**: gitignore does not untrack an already-committed
  file, so an auto-sync `git pull` can restore a bad `.mcp.json` after startup.
  `git rm --cached` on the repair path is a follow-up.

**Schema**: no change — `agent_name`, `scope` and `spawned_by_key_id` all exist, health is
derived, and `User.mcp_scope` is a Pydantic field, not a column.

**Flow**: `docs/memory/feature-flows/agent-mcp-key.md`

## Self-Acting MCP Tools — identity from the key, including the orchestrator's (#2975)

- **Status**: ✅ Implemented (2026-09-23)
- **Requirement ID**: MCP-SELF-ACTING
- **GitHub Issue**: #2975 (P1, reported by the operator via `trinity-system`)
- **Description**: `report`, the four canvas tools and the four metrics tools declare **no**
  agent-target parameter — they act AS the caller, so the publishing identity must come from
  the credential. That identity is resolved in ONE place,
  `src/mcp-server/src/access.ts::resolveActingAgent`, and the rule is an **allowlist** over
  the free-text `mcp_api_keys.scope` column (#1854, #2323):
  - `scope='agent'` with an `agent_name` → the calling agent (unchanged);
  - `scope='system'` with an `agent_name` → that agent. This is the platform orchestrator:
    `system_agent_service` mints `trinity-system`'s key agent-scoped and then flips the
    scope (`_set_system_scope`), and #1816 makes that permanent — the orchestrator's key is
    never re-minted as `agent`, so issuing it an agent-scoped key is not an available fix;
  - everything else refused, **including `connector`**, which carries an `agent_name` (it is
    bound to one agent) but is an END USER's consumption key — admitting it would let a
    client publish as the agent serving them. A `system` key with no `agent_name` is refused
    too: there is no identity to attribute the write to.
- **The name always comes from the key row, never from a parameter**, so admitting a scope
  widens identity by exactly zero — a system key already reaches every agent's data on the
  read surfaces.
- **The backend admits the system agent's own writes**: `POST /api/agents/{name}/reports`,
  the canvas writes and `POST /api/agents/{name}/metrics/points` are `AuthorizedAgent` plus
  the self-gate `dependencies.assert_own_agent`, which holds a system key to
  `trinity-system` (trinity-enterprise#719) — the identity these tools resolve — so the
  system agent's own writes succeed and another agent's are refused.
- **Impact this closes**: the daily `/fleet-health` run and the weekly ops review on
  `trinity-system` could read every surface and publish nothing; both fell back to
  `~/reports/` and the operator queue.
- **Tests**: `src/mcp-server/src/tools/self-acting-scope.test.ts` — every self-acting tool
  admits the system key and acts as `trinity-system`, an agent key is unchanged, and seven
  other credential shapes (user, connector, portal_delegate, ops, anonymous, a system key
  naming no agent, an unknown future scope) are refused without reaching the network.

## Permission Edges & Self-Change Grants — read over MCP (trinity-enterprise#991)

- **Status**: ✅ Implemented (2026-10-31)
- **Requirement ID**: MCP-EDGES-GRANTS-READ
- **GitHub Issue**: abilityai/trinity-enterprise#991
- **Description**: two read-only tools in `src/mcp-server/src/tools/permissions.ts`, so a
  reconciler can observe the two manifest rows it could not read before:
  - `get_agent_permissions(agent_name)` → `GET /api/agents/{name}/permissions?strict=true`.
    Returns `source_agent` and `permitted_agents` only. `available_agents` is dropped: it is the
    caller's roster, not data about the agent. The output carries
    `observed_within: "caller_reach_with_container"`, because the route lists only edge targets
    that have a container and that the caller can see. An edge missing from the list is not a
    removed edge. Strict mode makes a Docker fault an error (503), never "no edges".
    Access row `enforce` on `agent_name`: an agent key reads itself, an edge target, or an agent
    it spawned (the #3810 read set), the same set as the backend's access tier.
  - `get_agent_capability_grants(agent_name)` → `GET /api/agents/{name}/capability-grants`,
    returned verbatim (all five capabilities, `granted` true/false, `granted_by`, `granted_at`).
- **Scope is the route's, unchanged (ruling T1 = A, T2 = A).** No backend change. The grants
  route stays owner tier (`OwnedAgentByName`): an agent key reads itself or an agent it spawned,
  **never an edge peer**; a person key reads only as owner or admin (ent#756). The tool's access
  row is therefore `baselined` on that backend fence, not `enforce`, because an edge-gated row
  would claim an edge peer is admitted when the route refuses it. A refusal (the route's uniform
  404) is returned as an error that says "refused, not 'no grants'". A reconciler that observes
  a fleet it did not spawn reads with a person-scoped key (ent#1034), not through edges.
- **No write tools.** Granting an edge or a capability stays human-only (Invariant #8,
  grant-vs-use).
- **Tests**: `src/mcp-server/src/tools/permissions.test.ts`. It covers the route and strict flag,
  the dropped roster and the observability label, a 503 that stays an error, the grants payload
  verbatim, a refused peer that reads as refused, both access rows, and the gate as `server.ts`
  registers it (real transport, agent key: no edge refused before the backend, edge admitted, an
  edge peer's grants refused).
